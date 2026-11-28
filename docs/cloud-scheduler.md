# Cloud Scheduler

GitHub disables scheduled workflows after 60 days without repository activity. On 8 Nov 2026 it disabled all three midtable crons. Cloud Scheduler does not do that. The jobs below POST to the same Cloud Run routes, on the same UTC schedules, as the `midtable-scheduler` service account.

The GitHub workflows keep `workflow_dispatch` for a manual run. Their `schedule` blocks stay in this change so a re-enabled workflow is still a fallback. Do not click **Enable workflow** in the GitHub Actions UI until a follow-up removes those `schedule` blocks. Enabling a disabled workflow turns the cron back on, and it would run beside Cloud Scheduler.

Nothing in this setup is committed as a secret. Cloud Scheduler does not send `X-Cron-Secret`. `CRON_SECRET` stays on Cloud Run and in GitHub for manual runs and for the API's own league/platform job callbacks.

## Jobs

| GitHub workflow | Method and path | UTC schedule | Retry |
| --- | --- | --- | --- |
| Sync and score | `POST /internal/sync-and-score` with body `{}` | `55 */2 * * *` (00:55, 02:55, …, 22:55) | 3 retries after the first attempt (4 total). Backoff 5s, then 10s, then 20s. Give up after 30 minutes. |
| Draft maintenance | `POST /internal/draft-maintenance` | `*/5 * * * *` | none (one attempt, same as `curl -fsS`) |
| Sync FIFA rankings | `POST /internal/sync-fifa-rankings` | `15 6 * * 1` (Mondays 06:15) | none (one attempt, same as `curl -fsS`) |

Scheduler job ids: `midtable-sync-and-score`, `midtable-draft-maintenance`, `midtable-sync-fifa-rankings`. Region `us-central1`. Time zone `UTC`.

Each attempt deadline is 300s, the same as Cloud Run's default request timeout. `deploy-backend.yml` does not set `--timeout`. If a sync needs longer than that, raise the Cloud Run request timeout and `--attempt-deadline` together. GitHub's `curl` had no client timeout, but Cloud Run was already cutting the request off at 300s.

Sync and score's GitHub step also sent a best-effort `GET /health` to warm a cold instance, then retried only HTTP 403, 429, 502, 503, 504, and connection failures. Cloud Scheduler cannot do a warm-up request and cannot filter status codes. The sync job's three retries apply to every non-2xx, including 401 and 500. The handler already returns 502 for a failed sync, and the GitHub step retried 502. Draft maintenance and FIFA rankings do not retry, matching their workflows. A cold start sits inside the 300s deadline.

## Auth

`midtable-api` is deployed with `--allow-unauthenticated` so browsers and the Next.js app can call it. Cloud Run therefore does not check the OIDC token. The API does.

A request is allowed when either:

- `X-Cron-Secret` matches `CRON_SECRET` (GitHub manual runs, local curl, in-process job callbacks), or
- `Authorization: Bearer` is a Google OIDC token whose `aud` is `https://midtable-api/scheduler` and whose `email` is `midtable-scheduler@sitebot-532e0.iam.gserviceaccount.com`.

The audience is a fixed identifier, not the `run.app` URL, so it survives a URL change. It only works because this service verifies the token itself. Both values are Cloud Run env vars (`SCHEDULER_OIDC_AUDIENCE`, `SCHEDULER_SERVICE_ACCOUNT`). The backend deploy writes them, and `infra/cloud-scheduler.sh` sets the same pair. They are not secrets. Putting `CRON_SECRET` in a Scheduler header would store it on the job, where `gcloud scheduler jobs describe` can read it. OIDC avoids that.

Other `/internal` routes (`/internal/league-jobs/.../run`, `/internal/platform-jobs/.../run`) still require `X-Cron-Secret` only.

The script also grants `roles/run.invoker` on `midtable-api` to `midtable-scheduler`. That grant is what Cloud Run would enforce if the service stopped allowing anonymous calls. It does not lock the public API today.

## One-time setup

Run this from a checkout of the revision that is deployed, as a principal who can administer the project (Owner, or Cloud Scheduler Admin + Cloud Run Admin + Service Account Admin + Service Usage Admin, and permission to act as the new service account). Do not run it against a different project. It is safe to run again: it creates missing resources and updates jobs that already exist.

```bash
gcloud auth login
gcloud config set project sitebot-532e0

# Preview every gcloud command. This does not call Google.
bash infra/cloud-scheduler.sh --dry-run

# Enable Cloud Scheduler, create the service account, bind IAM,
# set the two API env vars, and create the three jobs paused.
bash infra/cloud-scheduler.sh
```

What that script runs:

1. `gcloud services enable cloudscheduler.googleapis.com --project=sitebot-532e0`
2. Create service account `midtable-scheduler@sitebot-532e0.iam.gserviceaccount.com` if it is missing.
3. Ensure the Cloud Scheduler service agent exists (`service-PROJECT_NUMBER@gcp-sa-cloudscheduler.iam.gserviceaccount.com`).
4. Grant that agent `roles/iam.serviceAccountTokenCreator` on `midtable-scheduler` so Scheduler can mint the OIDC token.
5. Grant `midtable-scheduler` `roles/run.invoker` on Cloud Run service `midtable-api` in `us-central1`.
6. `gcloud run services update midtable-api` with `--update-env-vars=SCHEDULER_SERVICE_ACCOUNT=midtable-scheduler@sitebot-532e0.iam.gserviceaccount.com,SCHEDULER_OIDC_AUDIENCE=https://midtable-api/scheduler`. This rolls a new revision. It merges those two variables and does not print the service spec, so other env values such as `CRON_SECRET` are not dumped. No new secret is created.
7. Create each job on a placeholder schedule that never fires (`0 0 30 2 *`, 30 February), pause it, then set the real schedule. New jobs stay paused. A later run updates the job and does not change paused versus enabled unless you pass `--pause` or `--resume`.

`GCP_PROJECT_ID` in GitHub must be `sitebot-532e0`. The deploy workflow sets the service-account email from that variable. If it ever differs from the script default, OIDC checks fail with 401.

There is no Secret Manager entry for these jobs. `PARSE_API_KEY` is already on the Cloud Run service and is what FIFA sync uses. Leave it there.

## Verify

Deploy the backend revision that contains the OIDC check before expecting a 200. An older revision ignores the new env vars and rejects a bearer token. The jobs are paused, so the cron will not fire on its own. `jobs run` executes once immediately:

```bash
gcloud scheduler jobs run midtable-draft-maintenance \
  --project=sitebot-532e0 --location=us-central1

gcloud scheduler jobs run midtable-sync-and-score \
  --project=sitebot-532e0 --location=us-central1

gcloud scheduler jobs run midtable-sync-fifa-rankings \
  --project=sitebot-532e0 --location=us-central1

gcloud scheduler jobs describe midtable-draft-maintenance \
  --project=sitebot-532e0 --location=us-central1 \
  --format='yaml(state,status,schedule,timeZone,httpTarget.uri)'

gcloud logging read \
  'resource.type="cloud_run_revision" AND resource.labels.service_name="midtable-api" AND httpRequest.requestUrl:"/internal/"' \
  --project=sitebot-532e0 --limit=20 --freshness=1h \
  --format='table(timestamp,httpRequest.status,httpRequest.requestUrl)'
```

A good run is HTTP 200 in the Cloud Run log. 401 means the serving revision does not have the OIDC env vars, or the audience or service-account email does not match the job. 503 with `Scheduler token verification unavailable` means the instance could not reach Google's JWKS (`https://www.googleapis.com/oauth2/v3/certs`). FIFA sync returns 503 when `PARSE_API_KEY` is empty, and 502 when Parse fails. Those are the same responses the GitHub workflows already saw.

Startup logs include `scheduler_oidc=True` when both env vars are set.

When all three manual runs look right, and the GitHub workflows are still disabled, enable the schedules:

```bash
bash infra/cloud-scheduler.sh --resume
```

## Roll back

```bash
bash infra/cloud-scheduler.sh --pause
```

Paused jobs do not run. Then re-enable **Sync and score**, **Draft maintenance**, and **Sync FIFA rankings** in the GitHub Actions UI. Their `schedule` blocks are still in the workflow files, so GitHub cron starts again and still sends `X-Cron-Secret`.

Leave the service account and the env vars in place. The API keeps accepting `X-Cron-Secret` either way. Pause rather than delete: Google's own docs disagree about whether a deleted job name can be reused in the project.

To turn OIDC off without removing the jobs, clear the two env vars on Cloud Run. Bearer tokens then get 401. Manual GitHub runs keep working.

## Cost

Cloud Scheduler bills the job, not each execution. The first 3 jobs on a billing account are free. Each job after that is $0.10 per job per 31 days. A paused job still counts. These three jobs cost $0 if the billing account has no other Cloud Scheduler jobs, in this project or any other. If it already has jobs, each of these three past the free three is $0.10 per 31 days.

Check this project with:

```bash
gcloud scheduler jobs list --project=sitebot-532e0 --location=us-central1
```

The free tier is per billing account, so jobs in other projects on the same account count too. Pricing: <https://cloud.google.com/scheduler/pricing>.

Cloud Run keeps serving the same requests the GitHub crons already triggered (draft maintenance every 5 minutes, sync every 2 hours, FIFA rankings weekly). This does not add a minimum instance. Sync no longer sends the extra `GET /health` warm-up.

## What still needs a decision

- Confirm the billing account's other Scheduler jobs before expecting a $0 line. The script does not list other projects.
- Remove the three `schedule` blocks only after `jobs run` returned 200 and `--resume` is on. This change does not remove them, because Scheduler is not live until those commands have been run, and the blocks are the rollback path above.
- The OIDC audience is `https://midtable-api/scheduler` on purpose. Switching it to the Cloud Run URL means changing the script default and `SCHEDULER_OIDC_AUDIENCE` in `deploy-backend.yml` together, then redeploying and re-running the script.
