"""Catalog continuity health: is every visible venue still being kept verified?

The checks look at outcomes rather than at any one job, so they catch a failing source
download, a stopped scheduler, a broken worker image, or a lease that no automated evidence can
renew, regardless of which component caused it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from paloma_data.catalog_pipeline import CatalogPipeline
from paloma_data.db import Database
from paloma_data.maintenance import (
    LEASE_RENEWAL_WINDOW_DAYS,
    as_utc,
    source_completion_times,
)


# Renewal starts with two weeks of runway. An automatically renewable lease that still has less
# than one week left has missed about fourteen consecutive renewal attempts.
RENEWAL_ALERT_RUNWAY_DAYS = 7
# Manual and provider leases cannot be extended by an ordinary refresh. Forecast them across the
# whole renewal window so a human has two weeks to re-attest before a venue disappears.
AT_RISK_HORIZON_DAYS = LEASE_RENEWAL_WINDOW_DAYS
# The worker sweeps twice a day; a lease that lapsed more than two runs ago was never swept.
EXPIRY_SWEEP_GRACE_HOURS = 25
MASS_SUPPRESSION_SHARE = 0.10
MASS_SUPPRESSION_MINIMUM = 5
FORECAST_LIMIT = 500
REPORTED_ITEMS_LIMIT = 25


def catalog_health(
    db: Database,
    *,
    source_freshness_days: Mapping[str, int],
    now: datetime | None = None,
) -> dict[str, Any]:
    current = now or datetime.now(timezone.utc)
    with db.connection() as conn:
        metrics = _publication_metrics(conn)
        completed_at = source_completion_times(conn)
        expiring = _expiring_non_renewable_leases(conn)
    pipeline = CatalogPipeline(db)
    at_risk: list[dict[str, Any]] = []
    forecast_errors = 0
    for lease in expiring:
        try:
            # One minute after expiry is the first instant the current lease no longer applies.
            decision = pipeline.forecast_candidate(
                lease["candidate_id"],
                at=lease["verification_expires_at"] + timedelta(minutes=1),
            )
        except Exception:
            forecast_errors += 1
            continue
        if decision.state != "verified":
            at_risk.append({**lease, "forecast_reason": decision.reason})
    return assess_catalog_health(
        metrics=metrics,
        source_completed_at=completed_at,
        source_freshness_days=source_freshness_days,
        at_risk=at_risk,
        forecast_errors=forecast_errors,
        now=current,
    )


def assess_catalog_health(
    *,
    metrics: Mapping[str, int],
    source_completed_at: Mapping[str, datetime | None],
    source_freshness_days: Mapping[str, int],
    at_risk: Sequence[Mapping[str, Any]],
    forecast_errors: int,
    now: datetime,
) -> dict[str, Any]:
    current = as_utc(now)
    problems: list[str] = []

    published = int(metrics.get("published") or 0)
    if published == 0:
        problems.append("no_published_establishments")
    for key in ("renewal_overdue", "expired_unswept", "lapsed_24h"):
        count = int(metrics.get(key) or 0)
        if count:
            problems.append(f"{key}:{count}")
    suppressed_24h = int(metrics.get("suppressed_24h") or 0)
    if suppressed_24h > max(
        MASS_SUPPRESSION_MINIMUM,
        MASS_SUPPRESSION_SHARE * (published + suppressed_24h),
    ):
        problems.append(f"mass_suppression_24h:{suppressed_24h}")
    if at_risk:
        problems.append(f"leases_at_risk:{len(at_risk)}")
    if forecast_errors:
        problems.append(f"forecast_errors:{forecast_errors}")

    sources: dict[str, dict[str, Any]] = {}
    for source, max_age_days in sorted(source_freshness_days.items()):
        completed = source_completed_at.get(source)
        age_days = (
            round((current - as_utc(completed)).total_seconds() / 86_400, 2)
            if completed is not None
            else None
        )
        stale = age_days is None or age_days > max_age_days
        sources[source] = {
            "completed_at": completed.isoformat() if completed is not None else None,
            "age_days": age_days,
            "max_age_days": max_age_days,
            "stale": stale,
        }
        if stale:
            problems.append(f"source_stale:{source}")

    return {
        "healthy": not problems,
        "problems": problems,
        "checked_at": current.isoformat(),
        "metrics": {key: int(value or 0) for key, value in sorted(metrics.items())},
        "sources": sources,
        "at_risk": [
            _json_item(item)
            for item in sorted(
                at_risk,
                key=lambda item: as_utc(item["verification_expires_at"]),
            )[:REPORTED_ITEMS_LIMIT]
        ],
        "thresholds": {
            "renewal_alert_runway_days": RENEWAL_ALERT_RUNWAY_DAYS,
            "at_risk_horizon_days": AT_RISK_HORIZON_DAYS,
            "expiry_sweep_grace_hours": EXPIRY_SWEEP_GRACE_HOURS,
            "mass_suppression_share": MASS_SUPPRESSION_SHARE,
            "mass_suppression_minimum": MASS_SUPPRESSION_MINIMUM,
        },
    }


def _publication_metrics(conn: Any) -> dict[str, int]:
    row = conn.execute(
        """
        select
          count(*) filter (where publication_state = 'published') as published,
          count(*) filter (
            where publication_state = 'published'
              and verification_tier = 'open_evidence'
              and verification_expires_at <= now() + make_interval(days => %s)
          ) as renewal_overdue,
          count(*) filter (
            where publication_state = 'published'
              and (
                verification_expires_at is null
                or verification_expires_at <= now() - make_interval(hours => %s)
              )
          ) as expired_unswept,
          count(*) filter (
            where publication_state = 'suppressed'
              and publication_evaluated_at > now() - interval '24 hours'
          ) as suppressed_24h,
          count(*) filter (
            where publication_state = 'suppressed'
              and publication_evaluated_at > now() - interval '24 hours'
              and starts_with(publication_reason, 'verification_expired')
          ) as lapsed_24h
        from public.establishments
        where catalog_candidate_id is not null
        """,
        (RENEWAL_ALERT_RUNWAY_DAYS, EXPIRY_SWEEP_GRACE_HOURS),
    ).fetchone()
    return {key: int(value or 0) for key, value in dict(row or {}).items()}


def _expiring_non_renewable_leases(conn: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        select catalog_candidate_id::text as candidate_id,
               id::text as establishment_id,
               name,
               city,
               verification_tier,
               verification_expires_at
        from public.establishments
        where publication_state = 'published'
          and catalog_candidate_id is not null
          and verification_tier <> 'open_evidence'
          and verification_expires_at is not null
          and verification_expires_at <= now() + make_interval(days => %s)
        order by verification_expires_at, id
        limit %s
        """,
        (AT_RISK_HORIZON_DAYS, FORECAST_LIMIT),
    ).fetchall()
    return [dict(row) for row in rows]


def _json_item(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: value.isoformat() if isinstance(value, datetime) else value
        for key, value in item.items()
    }
