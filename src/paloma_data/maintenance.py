"""Scheduled maintenance policy for the existing catalog.

Lease renewal is deliberately independent of bulk source ingestion: renewal re-decides each
identity from evidence already in Postgres, so a failing upstream download can delay fresh
evidence but cannot by itself cause a verified venue to lapse.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from paloma_data.catalog import CATALOG_DECISION_VERSION
from paloma_data.catalog_repository import CatalogRepository
from paloma_data.db import Database
from paloma_data.jobs import (
    JobRequest,
    PipelineQueue,
    catalog_refresh_requests,
    utc_now_iso,
)


# A lease is re-decided once it has two weeks of runway left. The managed worker attempts this
# twice a day, so a lapse needs about four weeks of consecutive failures, and catalog health
# alerts after one week without a successful renewal.
LEASE_RENEWAL_WINDOW_DAYS = 14
# Rows withdrawn only because a lease lapsed are retried daily for this long so they return as
# soon as renewable evidence exists. Older lapses are still covered by the full cohort refresh
# that follows every regulatory snapshot.
LAPSED_LEASE_RETRY_DAYS = 90
LEASE_RENEWAL_LIMIT = 5_000

# Sources are due by age rather than by calendar slot. A failed or skipped run is retried by the
# next daily trigger instead of waiting for the next twice-weekly or monthly window. Each cadence
# keeps several daily retries inside the expansion manifest's freshness contract (7 and 45 days).
REGULATORY_SOURCES = ("ca_abc", "datasf")
REGULATORY_REFRESH_AFTER = timedelta(hours=60)
DURABLE_SNAPSHOT_SOURCES = ("fsq", "overture", "wikidata")
DURABLE_REFRESH_AFTER = timedelta(days=29)
NEIGHBORHOOD_SOURCE = "datasf_neighborhoods"


def plan_scheduled_maintenance(
    completed_at: Mapping[str, datetime | None],
    *,
    now: datetime,
    fsq_bulk_configured: bool,
    licensed_verification_configured: bool,
    yelp_configured: bool,
) -> list[str]:
    """Return the ordered maintenance tasks due now.

    Free source snapshots are due whenever their last successful completion is older than
    their cadence, so failures self-heal on the next daily run. Metered provider work stays on
    the first UTC day of the month and is never retried daily.
    """
    current = as_utc(now)

    def due(source: str, after: timedelta) -> bool:
        value = completed_at.get(source)
        return value is None or as_utc(value) <= current - after

    tasks: list[str] = []
    if any(due(source, REGULATORY_REFRESH_AFTER) for source in REGULATORY_SOURCES):
        tasks.append("regulatory")
    for source in DURABLE_SNAPSHOT_SOURCES:
        if source == "fsq" and not fsq_bulk_configured:
            continue
        if due(source, DURABLE_REFRESH_AFTER):
            tasks.append(source)
    if due(NEIGHBORHOOD_SOURCE, DURABLE_REFRESH_AFTER):
        tasks.append("neighborhoods")
    if current.day == 1:
        if licensed_verification_configured:
            tasks.append("licensed-verification")
        if yelp_configured:
            tasks.append("provider-links")
    return tasks


def source_completion_times(conn: Any) -> dict[str, datetime | None]:
    rows = conn.execute(
        "select source, completed_at from ingest.source_sync_state"
    ).fetchall()
    return {str(row["source"]): row["completed_at"] for row in rows}


def enqueue_catalog_maintenance(
    db: Database,
    *,
    requested_by: str,
    max_attempts: int = 5,
) -> dict[str, Any]:
    """Queue due lease renewals, then the fail-closed expiry sweep.

    Both job types deduplicate while active, so the managed worker and the GitHub schedule can
    each enqueue this without creating duplicate work. Renewals are enqueued first so the queue
    re-decides them before the sweep looks for lapsed leases.
    """
    with db.connection() as conn:
        due = CatalogRepository(db).lease_renewal_candidate_ids(
            conn,
            renewal_window_days=LEASE_RENEWAL_WINDOW_DAYS,
            lapsed_retry_days=LAPSED_LEASE_RETRY_DAYS,
            limit=LEASE_RENEWAL_LIMIT,
        )
    queue = PipelineQueue(db)
    renewal: dict[str, Any] = {
        "run_id": None,
        "requested": 0,
        "created": 0,
        "deduplicated": 0,
    }
    if due:
        run_id = queue.create_run(
            "catalog_refresh",
            requested_by=requested_by,
            metadata={
                "purpose": "lease_renewal",
                "renewal_window_days": LEASE_RENEWAL_WINDOW_DAYS,
                "lapsed_retry_days": LAPSED_LEASE_RETRY_DAYS,
                "decision_version": CATALOG_DECISION_VERSION,
                "enqueued_at": utc_now_iso(),
            },
        )
        renewal = {
            "run_id": run_id,
            **queue.enqueue_many(
                run_id,
                catalog_refresh_requests(
                    due,
                    decision_version=CATALOG_DECISION_VERSION,
                    max_attempts=max_attempts,
                ),
            ),
        }
    sweep_run_id = queue.create_run(
        "catalog_sweep",
        requested_by=requested_by,
        metadata={"enqueued_at": utc_now_iso()},
    )
    sweep = {
        "run_id": sweep_run_id,
        **queue.enqueue_many(
            sweep_run_id,
            [
                JobRequest(
                    job_type="catalog_sweep",
                    dedupe_key="catalog_sweep",
                    payload={},
                    max_attempts=max_attempts,
                )
            ],
        ),
    }
    return {"lease_renewal": renewal, "expiry_sweep": sweep}


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
