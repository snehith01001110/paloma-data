import json
from pathlib import Path


EXPANSION = Path(".github/workflows/expansion.yml").read_text()
SYNC = Path(".github/workflows/sync.yml").read_text()
DEPLOY_WORKER = Path("deploy/gcp/deploy-worker.sh").read_text()
CATALOG_ALERT = json.loads(
    Path("deploy/gcp/monitoring/catalog-unhealthy.json").read_text()
)
CREDENTIALS = Path("supabase/functions/paloma-data-credentials/index.ts").read_text()


def test_expansion_is_manual_and_database_gated_in_development():
    assert "workflow_dispatch:" in EXPANSION
    assert "schedule:" not in EXPANSION
    # Development intentionally omits the GitHub environment approval gate. The
    # database release authorization and explicit CLI confirmation remain active.
    assert "environment: catalog-expansion" not in EXPANSION
    assert "paloma-data expansion-status --release-id" in EXPANSION
    assert "--require-ready" in EXPANSION
    assert "paloma-data catalog-publish" in EXPANSION
    assert '--release-id "$RELEASE_ID"' in EXPANSION
    assert "observe-field" in EXPANSION
    assert "RECORD_FIELD_OBSERVATION" in EXPANSION
    assert "paloma-data catalog-observe-field" in EXPANSION
    assert "review-field-conflict" in EXPANSION
    assert "REVIEW_FIELD_CONFLICT" in EXPANSION
    assert "paloma-data review-field-conflict" in EXPANSION
    assert "review-field-conflicts" in EXPANSION
    assert "REVIEW_FIELD_CONFLICTS" in EXPANSION
    assert "paloma-data review-field-conflicts" in EXPANSION
    assert "observe-establishment" in EXPANSION
    assert "RECORD_ESTABLISHMENT_OBSERVATION" in EXPANSION
    assert "paloma-data observe-establishment-field" in EXPANSION
    assert '--city "$CITY"' in EXPANSION
    assert "observe-manifest" in EXPANSION
    assert "RECORD_FIELD_MANIFEST" in EXPANSION
    assert "paloma-data catalog-observe-manifest" in EXPANSION
    assert "seed-reviewed" in EXPANSION
    assert "REVIEWED_IDENTITY_EXCEPTION" in EXPANSION
    assert "paloma-data catalog-seed-reviewed" in EXPANSION


def test_protected_review_resolution_supports_existing_catalog_cities():
    assert 'case "$ACTION" in' in EXPANSION
    assert "resolve-review|" in EXPANSION
    assert 'os.environ["PALOMA_CITIES"].split(",")' in EXPANSION
    assert "outside the configured maintenance region" in EXPANSION


def test_maintenance_workflow_has_no_new_publication_or_legacy_cutover_action():
    assert "catalog-publish" not in SYNC
    assert "catalog-cutover" not in SYNC
    assert "PALOMA_CATALOG_AUTO_PUBLISH" not in SYNC


def test_maintenance_workflow_checks_live_details_runtime_daily():
    assert "paloma-data live-details-health --require-healthy" in SYNC
    assert "if: github.event_name == 'schedule'" in SYNC


def test_manual_catalog_refresh_can_recover_suppressed_existing_records():
    assert (
        'paloma-data pipeline-enqueue-catalog --include-suppressed --city "$CITY" '
        '--limit "$LIMIT"'
    ) in SYNC


def test_scoped_oidc_credential_allows_only_the_two_reviewed_workflows():
    assert ".github/workflows/sync.yml@refs/heads/main" in CREDENTIALS
    assert ".github/workflows/expansion.yml@refs/heads/main" in CREDENTIALS
    assert 'new Set(["workflow_dispatch"])' in CREDENTIALS


def test_maintenance_uses_one_daily_trigger_planned_from_source_age():
    # Overlapping cron entries share one concurrency group, and GitHub keeps one pending run,
    # so the monthly and twice-weekly runs could cancel each other.
    assert SYNC.count("- cron:") == 1
    assert "github.event.schedule ==" not in SYNC
    assert "paloma-data maintenance-plan" in SYNC


def test_lease_renewal_does_not_depend_on_a_source_download_succeeding():
    maintenance = SYNC.split("- name: Scheduled maintenance", 1)[1].split("- name:", 1)[0]
    assert "set +e" in maintenance
    assert "step paloma-data sync-government" in maintenance
    assert maintenance.index("step paloma-data sync-government") < maintenance.index(
        "step paloma-data pipeline-enqueue-sweep"
    )
    assert 'if [ "${#failures[@]}" -gt 0 ]; then' in maintenance


def test_catalog_continuity_is_checked_even_after_a_failed_maintenance_step():
    assert "paloma-data catalog-health --require-healthy" in SYNC
    assert SYNC.count("if: ${{ !cancelled() && github.event_name == 'schedule' }}") == 2


def test_managed_worker_renews_leases_and_reports_catalog_health():
    assert "pipeline-worker,--enqueue-maintenance,--drain" in DEPLOY_WORKER
    assert ",--report-catalog-health" in DEPLOY_WORKER
    condition = CATALOG_ALERT["conditions"][0]["conditionMatchedLog"]["filter"]
    assert 'jsonPayload.event="catalog_health"' in condition
    assert "jsonPayload.healthy=false" in condition
