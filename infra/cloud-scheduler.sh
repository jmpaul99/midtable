#!/usr/bin/env bash
# Idempotent Cloud Scheduler setup for midtable's three internal cron routes.
#
# Replaces the GitHub Actions schedules (which GitHub disables after 60 days
# without repo activity) with HTTP jobs that POST to Cloud Run as the
# midtable-scheduler service account. The API verifies that OIDC token.
# This script does not read or send CRON_SECRET.
#
# New jobs are created paused so they cannot double-fire with a re-enabled
# GitHub schedule. Re-runs update jobs in place and leave PAUSED/ENABLED
# alone unless you pass --pause or --resume.
#
# Usage:
#   infra/cloud-scheduler.sh                 # create/update, new jobs paused
#   infra/cloud-scheduler.sh --resume        # same, then enable every job
#   infra/cloud-scheduler.sh --pause         # same, then pause every job
#   infra/cloud-scheduler.sh --dry-run       # print the first-run commands
#
# Defaults match production. Override with flags or env:
#   GCP_PROJECT_ID / --project     (sitebot-532e0)
#   GCP_REGION / --region          (us-central1)
#   CLOUD_RUN_SERVICE / --service  (midtable-api)
#   SCHEDULER_SA_NAME              (midtable-scheduler)
#   SCHEDULER_OIDC_AUDIENCE        (https://midtable-api/scheduler)
#
# Audience and service-account email must match the Cloud Run env vars set
# below and in .github/workflows/deploy-backend.yml. They are identifiers,
# not secrets.
#
# Do not point this at a project you do not mean to change. There is no
# dry-run inside gcloud itself; --dry-run only prints commands.

set -euo pipefail

DEFAULT_PROJECT="sitebot-532e0"
DEFAULT_REGION="us-central1"
DEFAULT_SERVICE="midtable-api"
DEFAULT_SA_NAME="midtable-scheduler"
DEFAULT_AUDIENCE="https://midtable-api/scheduler"
# Feb 30 never occurs. Create on this schedule, pause, then set the real
# schedule so a job cannot fire in the gap before pause. State cannot be
# set to PAUSED on create (it is output-only).
PLACEHOLDER_SCHEDULE="0 0 30 2 *"

PROJECT="${GCP_PROJECT_ID:-$DEFAULT_PROJECT}"
REGION="${GCP_REGION:-$DEFAULT_REGION}"
SERVICE="${CLOUD_RUN_SERVICE:-$DEFAULT_SERVICE}"
SA_NAME="${SCHEDULER_SA_NAME:-$DEFAULT_SA_NAME}"
AUDIENCE="${SCHEDULER_OIDC_AUDIENCE:-$DEFAULT_AUDIENCE}"
MODE="keep"
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: infra/cloud-scheduler.sh [--dry-run] [--pause | --resume]
       [--project ID] [--region REGION] [--service SERVICE]

Creates or updates three Cloud Scheduler HTTP jobs for midtable-api.
New jobs stay paused unless --resume is set. Does not send CRON_SECRET.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --pause)
      if [[ "$MODE" == "resume" ]]; then
        echo "Pass only one of --pause or --resume" >&2
        exit 2
      fi
      MODE="pause"
      shift
      ;;
    --resume)
      if [[ "$MODE" == "pause" ]]; then
        echo "Pass only one of --pause or --resume" >&2
        exit 2
      fi
      MODE="resume"
      shift
      ;;
    --project)
      [[ $# -ge 2 ]] || { echo "missing value for --project" >&2; exit 2; }
      PROJECT="$2"
      shift 2
      ;;
    --project=*)
      PROJECT="${1#*=}"
      shift
      ;;
    --region)
      [[ $# -ge 2 ]] || { echo "missing value for --region" >&2; exit 2; }
      REGION="$2"
      shift 2
      ;;
    --region=*)
      REGION="${1#*=}"
      shift
      ;;
    --service)
      [[ $# -ge 2 ]] || { echo "missing value for --service" >&2; exit 2; }
      SERVICE="$2"
      shift 2
      ;;
    --service=*)
      SERVICE="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z "$PROJECT" || -z "$REGION" || -z "$SERVICE" || -z "$SA_NAME" || -z "$AUDIENCE" ]]; then
  echo "Project, region, service, service-account name, and audience must be non-empty" >&2
  exit 2
fi

SA_EMAIL="${SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

# Quote like a shell only when the value would split or glob. Dry-run output
# stays copy-pasteable and still contains the cron expression as text.
shell_quote() {
  local value="$1"
  if [[ "$value" =~ [^a-zA-Z0-9_@./:=+,~-] ]]; then
    value=${value//\'/\'\\\'\'}
    printf "'%s'" "$value"
  else
    printf '%s' "$value"
  fi
}

run() {
  if [[ "$DRY_RUN" == 1 ]]; then
    printf '+'
    local arg
    for arg in "$@"; do
      printf ' %s' "$(shell_quote "$arg")"
    done
    printf '\n'
  else
    "$@"
  fi
}

echo "Project:  ${PROJECT}"
echo "Region:   ${REGION}"
echo "Service:  ${SERVICE}"
echo "SA:       ${SA_EMAIL}"
echo "Audience: ${AUDIENCE}"
echo "Mode:     ${MODE} (keep = new jobs paused, existing jobs unchanged)"
if [[ "$DRY_RUN" == 1 ]]; then
  echo "Dry-run shows the first-run path. It does not call gcloud."
  echo "Re-runs update an existing job and do not change PAUSED/ENABLED unless --pause or --resume."
fi

if [[ "$DRY_RUN" == 1 ]]; then
  PROJECT_NUMBER="PROJECT_NUMBER"
  API_URL="https://midtable-api.example.run.app"
else
  run gcloud --quiet services enable cloudscheduler.googleapis.com --project="$PROJECT"
  PROJECT_NUMBER="$(gcloud --quiet projects describe "$PROJECT" --format='value(projectNumber)')"
  API_URL="$(
    gcloud --quiet run services describe "$SERVICE" \
      --project="$PROJECT" \
      --region="$REGION" \
      --format='value(status.url)'
  )"
  API_URL="${API_URL%/}"
  if [[ -z "$PROJECT_NUMBER" || -z "$API_URL" ]]; then
    echo "Could not resolve the project number or Cloud Run URL for ${SERVICE}" >&2
    exit 1
  fi
fi

SCHEDULER_AGENT="service-${PROJECT_NUMBER}@gcp-sa-cloudscheduler.iam.gserviceaccount.com"

if [[ "$DRY_RUN" == 1 ]]; then
  run gcloud --quiet services enable cloudscheduler.googleapis.com --project="$PROJECT"
  run gcloud --quiet iam service-accounts create "$SA_NAME" \
    --project="$PROJECT" \
    --display-name="Midtable Cloud Scheduler"
  run gcloud --quiet services identity create \
    --service=cloudscheduler.googleapis.com \
    --project="$PROJECT"
else
  if ! gcloud --quiet iam service-accounts describe "$SA_EMAIL" --project="$PROJECT" >/dev/null 2>&1; then
    gcloud --quiet iam service-accounts create "$SA_NAME" \
      --project="$PROJECT" \
      --display-name="Midtable Cloud Scheduler"
  fi
  if ! gcloud --quiet iam service-accounts describe "$SCHEDULER_AGENT" --project="$PROJECT" >/dev/null 2>&1; then
    gcloud --quiet services identity create \
      --service=cloudscheduler.googleapis.com \
      --project="$PROJECT" \
      || gcloud --quiet beta services identity create \
        --service=cloudscheduler.googleapis.com \
        --project="$PROJECT"
  fi
fi

# Lets the Cloud Scheduler service agent mint OIDC tokens as midtable-scheduler.
run gcloud --quiet iam service-accounts add-iam-policy-binding "$SA_EMAIL" \
  --project="$PROJECT" \
  --member="serviceAccount:${SCHEDULER_AGENT}" \
  --role="roles/iam.serviceAccountTokenCreator"

# Invoker is what Cloud Run checks if the service ever stops allowing
# unauthenticated calls. Today the service is public and the app verifies
# the token itself. The binding is still the right grant for this account.
run gcloud --quiet run services add-iam-policy-binding "$SERVICE" \
  --project="$PROJECT" \
  --region="$REGION" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/run.invoker"

# Merge these env vars into the current revision. Values are not secrets.
# --format prints only the URL so the command output does not dump the
# service spec (that spec contains CRON_SECRET and other env values).
run gcloud --quiet run services update "$SERVICE" \
  --project="$PROJECT" \
  --region="$REGION" \
  --update-env-vars="SCHEDULER_SERVICE_ACCOUNT=${SA_EMAIL},SCHEDULER_OIDC_AUDIENCE=${AUDIENCE}" \
  --format="value(status.url)"

job_exists() {
  gcloud --quiet scheduler jobs describe "$1" \
    --project="$PROJECT" \
    --location="$REGION" >/dev/null 2>&1
}

job_state() {
  gcloud --quiet scheduler jobs describe "$1" \
    --project="$PROJECT" \
    --location="$REGION" \
    --format="value(state)"
}

apply_mode() {
  local name="$1"
  if [[ "$MODE" == "keep" ]]; then
    return 0
  fi
  if [[ "$DRY_RUN" == 1 ]]; then
    if [[ "$MODE" == "resume" ]]; then
      run gcloud --quiet scheduler jobs resume "$name" \
        --project="$PROJECT" \
        --location="$REGION"
    fi
    return 0
  fi
  local state
  state="$(job_state "$name")"
  if [[ "$MODE" == "resume" && "$state" == "PAUSED" ]]; then
    gcloud --quiet scheduler jobs resume "$name" \
      --project="$PROJECT" \
      --location="$REGION"
  elif [[ "$MODE" == "pause" && "$state" == "ENABLED" ]]; then
    gcloud --quiet scheduler jobs pause "$name" \
      --project="$PROJECT" \
      --location="$REGION"
  fi
}

# create_ref / update_ref are namerefs to extra flags that differ between
# `jobs create http` (--headers) and `jobs update http` (--update-headers).
apply_job() {
  local name="$1"
  local schedule="$2"
  local path="$3"
  local create_ref="$4"
  local update_ref="$5"
  shift 5
  local -n create_flags="$create_ref"
  local -n update_flags="$update_ref"
  local -a shared=("$@")
  local -a base=(
    --project="$PROJECT"
    --location="$REGION"
    --uri="${API_URL}${path}"
    --http-method=POST
    --oidc-service-account-email="$SA_EMAIL"
    --oidc-token-audience="$AUDIENCE"
    --time-zone=UTC
  )

  if [[ "$DRY_RUN" == 1 ]] || ! job_exists "$name"; then
    run gcloud --quiet scheduler jobs create http "$name" \
      --schedule="$PLACEHOLDER_SCHEDULE" \
      "${base[@]}" \
      "${shared[@]}" \
      "${create_flags[@]}"
    run gcloud --quiet scheduler jobs pause "$name" \
      --project="$PROJECT" \
      --location="$REGION"
    run gcloud --quiet scheduler jobs update http "$name" \
      --schedule="$schedule" \
      "${base[@]}" \
      "${shared[@]}" \
      "${update_flags[@]}"
  else
    run gcloud --quiet scheduler jobs update http "$name" \
      --schedule="$schedule" \
      "${base[@]}" \
      "${shared[@]}" \
      "${update_flags[@]}"
  fi
  apply_mode "$name"
}

# GitHub "Sync and score": 4 total attempts (1 + 3 retries), backoff 5s, 10s, 20s.
# Retries only 403/429/502/503/504 and connection failures. Scheduler cannot
# filter status codes, so these 3 retries apply to every non-2xx. The handler
# already turns sync failures into HTTP 502, which the workflow retried.
# attempt-deadline matches Cloud Run's default request timeout (300s). The
# deploy workflow does not set --timeout. max-retry-duration caps the retry
# window; 0 would mean "until the retry count is exhausted" with no time cap.
sync_create_only=(
  --headers="Content-Type=application/json"
  --message-body="{}"
)
sync_update_only=(
  --update-headers="Content-Type=application/json"
  --message-body="{}"
)
apply_job midtable-sync-and-score "55 */2 * * *" /internal/sync-and-score \
  sync_create_only sync_update_only \
  --description="Sync and score (GitHub workflow sync.yml)" \
  --attempt-deadline=300s \
  --max-retry-attempts=3 \
  --min-backoff=5s \
  --max-backoff=20s \
  --max-doublings=2 \
  --max-retry-duration=1800s

# GitHub "Draft maintenance": one curl -fsS, no in-step retry.
draft_create_only=()
draft_update_only=()
apply_job midtable-draft-maintenance "*/5 * * * *" /internal/draft-maintenance \
  draft_create_only draft_update_only \
  --description="Draft maintenance (GitHub workflow draft-maintenance.yml)" \
  --attempt-deadline=300s \
  --max-retry-attempts=0 \
  --max-retry-duration=0s

# GitHub "Sync FIFA rankings": one curl -fsS, no in-step retry.
fifa_create_only=()
fifa_update_only=()
apply_job midtable-sync-fifa-rankings "15 6 * * 1" /internal/sync-fifa-rankings \
  fifa_create_only fifa_update_only \
  --description="Sync FIFA rankings (GitHub workflow sync-fifa-rankings.yml)" \
  --attempt-deadline=300s \
  --max-retry-attempts=0 \
  --max-retry-duration=0s

cat <<EOF

Jobs are defined. Mode was '${MODE}'.
Verify while paused (does not wait for the cron):

  gcloud scheduler jobs run midtable-draft-maintenance --project=${PROJECT} --location=${REGION}
  gcloud scheduler jobs run midtable-sync-and-score --project=${PROJECT} --location=${REGION}
  gcloud scheduler jobs run midtable-sync-fifa-rankings --project=${PROJECT} --location=${REGION}

Then confirm Cloud Run returned 200 before enabling the schedules:

  bash infra/cloud-scheduler.sh --resume
EOF
