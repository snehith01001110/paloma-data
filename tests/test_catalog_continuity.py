from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from typer.testing import CliRunner

import paloma_data.catalog_health as health_module
import paloma_data.cli as cli_module
import paloma_data.jobs as jobs_module
import paloma_data.maintenance as maintenance_module
from paloma_data.catalog import CatalogDecision
from paloma_data.catalog_health import assess_catalog_health
from paloma_data.catalog_pipeline import CatalogPipeline
from paloma_data.jobs import PipelineJob, PipelineJobHandler
from paloma_data.maintenance import plan_scheduled_maintenance


NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
FRESHNESS = {"ca_abc": 7, "datasf": 7, "fsq": 45, "overture": 45, "wikidata": 45}


class _Connection:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        return self

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class _Database:
    def __init__(self):
        self.conn = _Connection()

    @contextmanager
    def connection(self):
        yield self.conn


def _sources(**overrides):
    values = {
        "ca_abc": NOW - timedelta(hours=1),
        "datasf": NOW - timedelta(hours=1),
        "fsq": NOW - timedelta(days=1),
        "overture": NOW - timedelta(days=1),
        "wikidata": NOW - timedelta(days=1),
        "datasf_neighborhoods": NOW - timedelta(days=1),
    }
    values.update(overrides)
    return values


def _plan(completed_at, *, now=NOW, fsq=True, licensed=False, yelp=False):
    return plan_scheduled_maintenance(
        completed_at,
        now=now,
        fsq_bulk_configured=fsq,
        licensed_verification_configured=licensed,
        yelp_configured=yelp,
    )


def test_nothing_is_due_while_every_source_is_current():
    assert _plan(_sources()) == []


def test_a_failed_regulatory_source_is_retried_by_the_next_daily_run():
    # DataSF last succeeded in September while ABC kept succeeding. The calendar schedule
    # waited for the next Monday or Thursday and the failure blocked lease renewal.
    plan = _plan(_sources(datasf=datetime(2026, 9, 7, tzinfo=timezone.utc)))

    assert plan == ["regulatory"]


def test_regulatory_evidence_refreshes_about_every_three_days():
    assert _plan(_sources(ca_abc=NOW - timedelta(hours=59))) == []
    assert _plan(_sources(ca_abc=NOW - timedelta(hours=60))) == ["regulatory"]


def test_durable_snapshots_are_due_individually_and_skip_unconfigured_fsq():
    stale = NOW - timedelta(days=40)

    plan = _plan(
        _sources(fsq=stale, wikidata=stale, datasf_neighborhoods=None),
        fsq=False,
    )

    assert plan == ["wikidata", "neighborhoods"]


def test_metered_provider_work_only_runs_on_the_first_utc_day():
    first = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
    current = _sources(
        **{source: first - timedelta(hours=1) for source in _sources()}
    )

    assert _plan(current, now=first, licensed=True, yelp=True) == [
        "licensed-verification",
        "provider-links",
    ]
    assert _plan(current, now=first) == []
    assert _plan(_sources(), licensed=True, yelp=True) == []


class _Queue:
    def __init__(self):
        self.runs = []
        self.jobs = []

    def create_run(self, run_type, *, requested_by, metadata=None):
        self.runs.append((run_type, requested_by, metadata))
        return f"run-{len(self.runs)}"

    def enqueue_many(self, run_id, jobs):
        jobs = list(jobs)
        self.jobs.extend((run_id, job) for job in jobs)
        return {"requested": len(jobs), "created": len(jobs), "deduplicated": 0}


def _patch_maintenance(monkeypatch, due):
    queue = _Queue()
    requested = {}

    class _Repository:
        def __init__(self, _db):
            pass

        def lease_renewal_candidate_ids(self, _conn, **kwargs):
            requested.update(kwargs)
            return list(due)

    monkeypatch.setattr(maintenance_module, "CatalogRepository", _Repository)
    monkeypatch.setattr(maintenance_module, "PipelineQueue", lambda _db: queue)
    return queue, requested


def test_maintenance_queues_due_renewals_before_the_expiry_sweep(monkeypatch):
    queue, requested = _patch_maintenance(monkeypatch, ["candidate-1", "candidate-2"])

    result = maintenance_module.enqueue_catalog_maintenance(
        _Database(),
        requested_by="test",
    )

    assert requested == {"renewal_window_days": 14, "lapsed_retry_days": 90, "limit": 5000}
    assert [run[0] for run in queue.runs] == ["catalog_refresh", "catalog_sweep"]
    assert queue.runs[0][2]["purpose"] == "lease_renewal"
    assert [job.job_type for _, job in queue.jobs] == [
        "candidate_refresh",
        "candidate_refresh",
        "catalog_sweep",
    ]
    assert queue.jobs[-1][1].dedupe_key == "catalog_sweep"
    assert result["lease_renewal"]["created"] == 2
    assert result["expiry_sweep"]["created"] == 1


def test_maintenance_still_queues_the_sweep_when_no_lease_is_due(monkeypatch):
    queue, _ = _patch_maintenance(monkeypatch, [])

    result = maintenance_module.enqueue_catalog_maintenance(
        _Database(),
        requested_by="test",
    )

    assert [run[0] for run in queue.runs] == ["catalog_sweep"]
    assert result["lease_renewal"] == {
        "run_id": None,
        "requested": 0,
        "created": 0,
        "deduplicated": 0,
    }


def test_sweep_redecides_lapsed_leases_before_withdrawing(monkeypatch):
    order = []

    class _Repository:
        def __init__(self, _db):
            pass

        def expired_publication_candidate_ids(self, _conn, *, limit):
            order.append("select")
            return ["renewable", "lapsed", "broken"]

        def withdraw_expired(self, _conn):
            order.append("withdraw")
            return 2

    class _Pipeline:
        def __init__(self, _db):
            pass

        def refresh_candidate(self, candidate_id):
            order.append(candidate_id)
            if candidate_id == "broken":
                raise RuntimeError("postgresql://worker:secret@db.example/paloma unavailable")
            action = "refreshed" if candidate_id == "renewable" else "suppressed"
            return {"publication_action": action}

    monkeypatch.setattr(jobs_module, "CatalogRepository", _Repository)
    monkeypatch.setattr(jobs_module, "CatalogPipeline", _Pipeline)
    database = _Database()
    job = PipelineJob(
        id="11111111-1111-1111-1111-111111111111",
        message_id=1,
        job_type="catalog_sweep",
        payload={},
        attempt_no=1,
        max_attempts=5,
        run_ids=(),
    )

    result = PipelineJobHandler(SimpleNamespace(), database).handle(job)

    assert order == ["select", "renewable", "lapsed", "broken", "withdraw"]
    assert result["redecision_actions"] == {"refreshed": 1, "suppressed": 1}
    assert result["redecision_errors"] == 1
    assert "secret" not in result["redecision_error_samples"][0]
    assert result["expired_withdrawn"] == 2
    assert database.conn.commits == 1


def test_forecast_rolls_back_every_revalidation_side_effect():
    database = _Database()
    pipeline = CatalogPipeline.__new__(CatalogPipeline)
    pipeline.db = database
    seen = {}
    decision = CatalogDecision(
        state="needs_verification",
        reason="verification_expired_or_not_storable:v7",
        reasons=("verification_expired_or_not_storable",),
        identity_confidence=0.99,
    )

    def current_decision(_conn, candidate_id, *, now=None):
        seen.update(candidate_id=candidate_id, now=now)
        return decision

    pipeline._current_decision = current_decision

    assert pipeline.forecast_candidate("candidate-1", at=NOW) is decision
    assert seen == {"candidate_id": "candidate-1", "now": NOW}
    assert database.conn.rollbacks == 1
    assert database.conn.commits == 0
    assert "pg_advisory_xact_lock" in database.conn.statements[0][0]


def _metrics(**overrides):
    values = {
        "published": 200,
        "renewal_overdue": 0,
        "expired_unswept": 0,
        "suppressed_24h": 0,
        "lapsed_24h": 0,
    }
    values.update(overrides)
    return values


def _assess(*, metrics=None, sources=None, at_risk=(), forecast_errors=0):
    return assess_catalog_health(
        metrics=metrics or _metrics(),
        source_completed_at=_sources() if sources is None else sources,
        source_freshness_days=FRESHNESS,
        at_risk=at_risk,
        forecast_errors=forecast_errors,
        now=NOW,
    )


def test_a_continuously_renewed_catalog_is_healthy():
    result = _assess()

    assert result["healthy"] is True
    assert result["problems"] == []


def test_a_stalled_source_is_reported_inside_its_freshness_contract():
    result = _assess(sources=_sources(datasf=NOW - timedelta(days=8), fsq=None))

    assert result["healthy"] is False
    assert result["problems"] == ["source_stale:datasf", "source_stale:fsq"]
    assert result["sources"]["datasf"]["age_days"] == 8.0
    assert result["sources"]["fsq"]["completed_at"] is None


def test_missed_renewals_lapses_and_unswept_expiry_are_unhealthy():
    result = _assess(metrics=_metrics(renewal_overdue=3, expired_unswept=1, lapsed_24h=2))

    assert result["problems"] == ["renewal_overdue:3", "expired_unswept:1", "lapsed_24h:2"]


def test_mass_suppression_needs_absolute_and_relative_size():
    assert _assess(metrics=_metrics(suppressed_24h=5))["healthy"] is True
    assert _assess(metrics=_metrics(suppressed_24h=22))["healthy"] is True
    assert _assess(metrics=_metrics(suppressed_24h=30))["problems"] == [
        "mass_suppression_24h:30"
    ]
    assert _assess(metrics=_metrics(published=20, suppressed_24h=6))["problems"] == [
        "mass_suppression_24h:6"
    ]


def test_an_empty_catalog_is_unhealthy():
    assert _assess(metrics=_metrics(published=0))["problems"] == [
        "no_published_establishments"
    ]


def test_health_forecasts_expiring_manual_leases_just_after_expiry(monkeypatch):
    expiry = NOW + timedelta(days=2)
    leases = [
        {
            "candidate_id": candidate_id,
            "establishment_id": f"establishment-{candidate_id}",
            "name": candidate_id.title(),
            "city": "Napa",
            "verification_tier": "manual",
            "verification_expires_at": expiry,
        }
        for candidate_id in ("renewable", "winery", "broken")
    ]
    forecasts = []

    class _Pipeline:
        def __init__(self, _db):
            pass

        def forecast_candidate(self, candidate_id, *, at):
            forecasts.append((candidate_id, at))
            if candidate_id == "broken":
                raise RuntimeError("forecast failed")
            state = "verified" if candidate_id == "renewable" else "needs_verification"
            return CatalogDecision(
                state=state,
                reason=f"{state}:v7",
                reasons=(state,),
                identity_confidence=0.99,
            )

    monkeypatch.setattr(health_module, "_publication_metrics", lambda _conn: _metrics())
    monkeypatch.setattr(health_module, "source_completion_times", lambda _conn: _sources())
    monkeypatch.setattr(
        health_module,
        "_expiring_non_renewable_leases",
        lambda _conn: leases,
    )
    monkeypatch.setattr(health_module, "CatalogPipeline", _Pipeline)

    result = health_module.catalog_health(
        _Database(),
        source_freshness_days=FRESHNESS,
        now=NOW,
    )

    assert forecasts[0] == ("renewable", expiry + timedelta(minutes=1))
    assert [item["candidate_id"] for item in result["at_risk"]] == ["winery"]
    assert result["at_risk"][0]["verification_expires_at"] == expiry.isoformat()
    assert result["at_risk"][0]["forecast_reason"] == "needs_verification:v7"
    assert result["problems"] == ["leases_at_risk:1", "forecast_errors:1"]


def test_sync_government_still_reevaluates_when_one_source_fails(monkeypatch):
    calls = []

    class _Stager:
        def run_snapshot(self, source, _mode, _records):
            calls.append(source)
            if source == "datasf":
                raise RuntimeError("Redirect response '301 Moved Permanently'")
            return {"status": "succeeded"}

    class _Catalog:
        db = object()

        def reevaluate(self, *, city, limit):
            calls.append("reevaluate")
            return {"verified": 1}

    monkeypatch.setattr(
        cli_module,
        "_components",
        lambda: (SimpleNamespace(), None, _Stager(), _Catalog()),
    )
    monkeypatch.setattr(
        cli_module,
        "_adapter",
        lambda _source, _settings: SimpleNamespace(incremental=lambda: iter(())),
    )
    monkeypatch.setattr(cli_module, "_geocode_only", lambda _db: {})

    result = CliRunner().invoke(cli_module.app, ["sync-government"])

    assert result.exit_code == 1
    assert calls == ["ca_abc", "datasf", "reevaluate"]
    payload = json.loads(result.stdout)
    assert payload["failed_sources"] == ["datasf"]
    assert payload["ca_abc"] == {"status": "succeeded"}
    assert "301" in payload["datasf"]["error"]


def test_worker_drains_and_reports_health_even_when_renewal_enqueue_fails(monkeypatch):
    events = []
    drained = []

    class _Worker:
        def __init__(self, *_args, **_kwargs):
            pass

        def run(self, **_kwargs):
            drained.append(True)
            return {"unresolved_retries": 0, "dead": 0}

    def failing_enqueue(_db, *, requested_by):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(cli_module, "_components", lambda: (SimpleNamespace(), None, None, None))
    monkeypatch.setattr(cli_module, "PipelineQueue", lambda _db: None)
    monkeypatch.setattr(cli_module, "PipelineJobHandler", lambda _settings, _db: None)
    monkeypatch.setattr(cli_module, "PipelineWorker", _Worker)
    monkeypatch.setattr(cli_module, "enqueue_catalog_maintenance", failing_enqueue)
    monkeypatch.setattr(
        cli_module,
        "_catalog_health_report",
        lambda _db: {"healthy": False, "problems": ["lapsed_24h:3"]},
    )
    monkeypatch.setattr(cli_module, "emit_event", events.append)

    result = CliRunner().invoke(
        cli_module.app,
        ["pipeline-worker", "--drain", "--enqueue-maintenance", "--report-catalog-health"],
    )

    assert result.exit_code == 1
    assert drained == [True]
    assert [event["event"] for event in events] == [
        "maintenance_enqueue_failed",
        "catalog_health",
    ]
    assert events[1]["healthy"] is False
    assert events[1]["severity"] == "ERROR"
