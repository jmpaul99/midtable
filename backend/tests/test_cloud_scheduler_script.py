"""The Cloud Scheduler script stays aligned with the workflows and the deploy env."""

from __future__ import annotations

import subprocess
from pathlib import Path

from app.auth.scheduler_oidc import SCHEDULER_HTTP_PATHS

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "infra" / "cloud-scheduler.sh"
DOCS = ROOT / "docs" / "cloud-scheduler.md"
DEPLOY = ROOT / ".github" / "workflows" / "deploy-backend.yml"

AUDIENCE = "https://midtable-api/scheduler"
SA = "midtable-scheduler@sitebot-532e0.iam.gserviceaccount.com"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        check=False,
        capture_output=True,
        text=True,
    )


def test_dry_run_prints_three_paused_oidc_jobs():
    result = _run("--dry-run")
    assert result.returncode == 0, result.stderr
    output = result.stdout
    assert "gcloud" not in result.stderr
    assert SA in output
    assert AUDIENCE in output
    assert "--time-zone=UTC" in output
    assert "55 */2 * * *" in output
    assert "*/5 * * * *" in output
    assert "15 6 * * 1" in output
    assert "--max-retry-attempts=3" in output
    assert "--min-backoff=5s" in output
    assert "--max-backoff=20s" in output
    assert "--max-doublings=2" in output
    assert "--attempt-deadline=300s" in output
    assert output.count("--max-retry-attempts=0") >= 2
    assert output.count("scheduler jobs pause") == 3
    assert "scheduler jobs resume" not in output
    assert "X-Cron-Secret" not in output
    assert "CRON_SECRET" not in output
    for path in SCHEDULER_HTTP_PATHS:
        assert path in output
    assert "roles/run.invoker" in output
    assert "roles/iam.serviceAccountTokenCreator" in output
    assert "cloudscheduler.googleapis.com" in output


def test_dry_run_resume_enables_jobs_and_does_not_call_gcloud():
    result = _run("--dry-run", "--resume")
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("scheduler jobs resume") == 3
    assert result.stderr == ""


def test_unknown_argument_exits_2():
    result = _run("--nope")
    assert result.returncode == 2


def test_pause_and_resume_together_exit_2():
    result = _run("--pause", "--resume", "--dry-run")
    assert result.returncode == 2


def test_docs_and_deploy_match_the_script_contract():
    script = SCRIPT.read_text()
    docs = DOCS.read_text()
    deploy = DEPLOY.read_text()
    assert AUDIENCE in script
    assert AUDIENCE in docs
    assert f"SCHEDULER_OIDC_AUDIENCE={AUDIENCE}" in deploy
    assert "midtable-scheduler@${{ env.PROJECT_ID }}.iam.gserviceaccount.com" in deploy
    assert SA in docs
    for cron in ("55 */2 * * *", "*/5 * * * *", "15 6 * * 1"):
        assert cron in script
        assert cron in docs
    for name in (
        "sync.yml",
        "draft-maintenance.yml",
        "sync-fifa-rankings.yml",
    ):
        workflow = (ROOT / ".github" / "workflows" / name).read_text()
        assert "schedule:" in workflow
        assert "workflow_dispatch:" in workflow
