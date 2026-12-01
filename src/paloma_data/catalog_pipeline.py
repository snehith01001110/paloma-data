from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from paloma_data.adapters.foursquare_api import (
    FoursquarePlacesAPI,
    FoursquarePlaceUnusableError,
)
from paloma_data.catalog import (
    CATALOG_DECISION_VERSION,
    CatalogDecision,
    FSQ_OS_FRESHNESS_DAYS,
    HARD_NEGATIVE_FLAGS,
    IdentityDecision,
    LinkedSource,
    VerificationEvidence,
    decide_candidate,
    decide_identity,
    manual_attestation,
    provider_verification,
)
from paloma_data.catalog_repository import CatalogRepository
from paloma_data.candidate_observations import CandidateObservationManifest
from paloma_data.db import Database
from paloma_data.evidence_ledger import (
    append_candidate_source_observations,
    append_manual_candidate_observation,
)
from paloma_data.expansion import ExpansionGate
from paloma_data.field_resolution import resolve_candidate_observations
from paloma_data.models import SourceRecord
from paloma_data.normalizers import normalize_address, normalize_name
from paloma_data.taxonomy import BAR_TYPES


class CatalogPipeline:
    """Private candidate construction, verification, and explicit promotion."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.repo = CatalogRepository(db)
        self.expansion_gate = ExpansionGate(db)

    def discover(
        self,
        *,
        city: str | None,
        limit: int,
        evaluation_mode: str = "trial",
        anchor_sources: tuple[str, ...] = ("fsq",),
    ) -> dict[str, Any]:
        counters: dict[str, Any] = {
            "anchors_considered": 0,
            "anchors_already_linked": 0,
            "candidates_created": 0,
            "anchors_linked": 0,
            "sources_linked": 0,
            "match_reviews": 0,
            "decisions": defaultdict(int),
            "candidate_ids": [],
        }
        with self.db.connection() as conn:
            anchors = self.repo.discoverable_anchors(
                conn,
                city=city,
                limit=limit,
                anchor_sources=anchor_sources,
            )
            for anchor in anchors:
                counters["anchors_considered"] += 1
                # The batch was selected before processing began. Correlating an earlier anchor
                # can claim a later source identity, so recheck the exact link at the write
                # boundary instead of creating a rejected, source-less orphan candidate.
                if self.repo.candidate_id_for_source(conn, anchor) is not None:
                    counters["anchors_already_linked"] += 1
                    continue
                candidate_id, created = self._candidate_for_anchor(conn, anchor)
                counters["candidate_ids"].append(candidate_id)
                counters["candidates_created"] += int(created)
                self.repo.link_source(
                    conn,
                    candidate_id,
                    anchor,
                    confidence=1.0,
                    method="anchor_source_id",
                )
                counters["anchors_linked"] += 1
                self.repo.promote_anchor_if_better(conn, candidate_id, anchor)
                linked, reviews = self._correlate(conn, candidate_id, anchor)
                counters["sources_linked"] += linked
                counters["match_reviews"] += reviews

                links = self._validated_links(conn, candidate_id, anchor)
                decision = self._decide_candidate(
                    conn,
                    candidate_id,
                    links,
                    self.repo.verifications(conn, candidate_id),
                    mode="production",
                )
                decision = self._apply_candidate_observations(
                    conn, candidate_id, decision
                )
                self.repo.save_evaluation(
                    conn,
                    candidate_id,
                    decision,
                    mode=evaluation_mode,
                )
                counters["decisions"][decision.state] += 1
                if counters["anchors_considered"] % 100 == 0:
                    conn.commit()
            conn.commit()
        counters["decisions"] = dict(counters["decisions"])
        return counters

    def seed_reviewed_identity_exception(
        self,
        source_record_id: str,
        *,
        reviewer: str,
        evidence_urls: tuple[str, ...],
        expected_city: str,
        venue_type: str,
        note: str,
        abc_source_record_id: str | None = None,
        lease_days: int = 90,
    ) -> dict[str, Any]:
        """Stage and manually verify one exact FSQ row with a reviewed identity conflict.

        This is deliberately narrower than normal discovery: it accepts only an open, recent
        FSQ row carrying ``consumer_identity_conflict`` and immediately binds a named manual
        attestation to that exact source ID. It never materializes a public establishment.
        """
        if not expected_city.strip():
            raise ValueError("An exact city guardrail is required")
        if not note.strip():
            raise ValueError("A review note is required for an identity exception")

        with self.db.connection() as conn:
            conn.execute(
                "select pg_advisory_xact_lock(hashtext('paloma_reviewed_identity:' || %s))",
                (source_record_id,),
            )
            anchor = self.repo.source_record(
                conn,
                source="fsq",
                source_record_id=source_record_id,
            )
            if anchor is None:
                raise ValueError(f"Unknown or retired FSQ source record: {source_record_id}")
            if anchor.city.casefold() != expected_city.casefold():
                raise ValueError(
                    f"Source city {anchor.city!r} does not match guardrail {expected_city!r}"
                )
            if anchor.source_status != "open":
                raise ValueError("Identity exceptions require an open FSQ source record")
            if set(anchor.quality_flags) & HARD_NEGATIVE_FLAGS:
                raise ValueError("Identity exceptions cannot override a hard-negative FSQ flag")
            if "consumer_identity_conflict" not in anchor.quality_flags:
                raise ValueError(
                    "This action is only for FSQ rows flagged consumer_identity_conflict"
                )
            now = datetime.now(timezone.utc)
            if anchor.source_updated_at is None or anchor.source_updated_at < now - timedelta(
                days=FSQ_OS_FRESHNESS_DAYS
            ):
                raise ValueError("Identity exceptions require a recent FSQ source record")

            candidate_id = self.repo.candidate_id_for_source(conn, anchor)
            created = False
            if candidate_id is not None:
                if self.repo.materialized_publication(conn, candidate_id) is not None:
                    raise ValueError(
                        "The exact FSQ source is already attached to a materialized establishment"
                    )
            else:
                candidate_id, created = self._candidate_for_anchor(conn, anchor)
                self.repo.link_source(
                    conn,
                    candidate_id,
                    anchor,
                    confidence=1.0,
                    method="reviewed_identity_exception:anchor_source_id",
                    metadata={
                        "policy": "paloma-curation-v1",
                        "source_quality_flag": "consumer_identity_conflict",
                    },
                )
            self.repo.promote_anchor_if_better(conn, candidate_id, anchor)
            abc_linked = False
            if abc_source_record_id:
                abc = self.repo.source_record(
                    conn,
                    source="ca_abc",
                    source_record_id=abc_source_record_id,
                )
                if abc is None:
                    raise ValueError(
                        f"Unknown or retired ABC source record: {abc_source_record_id}"
                    )
                if not _reviewed_abc_identity_allowed(anchor, abc, expected_city):
                    raise ValueError(
                        "The reviewed ABC source does not match the exact FSQ premise"
                    )
                abc_linked = self.repo.link_source(
                    conn,
                    candidate_id,
                    abc,
                    confidence=0.99,
                    method="reviewed_identity_exception:abc_premise",
                    metadata={
                        "policy": "paloma-curation-v1",
                        "reviewer": reviewer.strip(),
                        "evidence_urls": list(evidence_urls),
                        "note": note.strip(),
                    },
                )
            linked, reviews = self._correlate(conn, candidate_id, anchor)
            verification = manual_attestation(
                anchor,
                reviewer=reviewer,
                evidence_urls=evidence_urls,
                outcome="pass",
                venue_type=venue_type,
                note=note,
                identity_override="consumer_identity_conflict",
                lease_days=lease_days,
            )
            self.repo.save_verification(conn, candidate_id, verification)
            decision = self._evaluate_candidate(conn, candidate_id)
            conn.commit()

        return {
            "candidate_id": candidate_id,
            "candidate_created": created,
            "abc_source_linked": abc_linked,
            "sources_linked": linked,
            "match_reviews": reviews,
            "candidate_state": decision.state,
            "decision_reason": decision.reason,
            "verification_tier": decision.verification_tier,
            "verification_expires_at": verification.expires_at.isoformat(),
            "publication_mutated": False,
        }

    def verify_with_foursquare(
        self,
        api: FoursquarePlacesAPI,
        *,
        city: str | None,
        limit: int,
        mode: str,
        lease_days: int,
        candidate_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        if mode not in {"trial", "production"}:
            raise ValueError("verification mode must be trial or production")
        if mode == "production" and api.storage_policy != "contract":
            raise RuntimeError(
                "Production verification requires an explicit Foursquare storage contract"
            )

        results: list[dict[str, Any]] = []
        counters = {
            "considered": 0,
            "api_calls": 0,
            "missing_fsq_anchor": 0,
            "api_not_found": 0,
            "api_unusable": 0,
            "passed": 0,
            "failed": 0,
            "inconclusive": 0,
            "decisions": defaultdict(int),
        }
        with self.db.connection() as conn:
            ids = (
                candidate_ids
                if candidate_ids is not None
                else self.repo.verification_candidate_ids(
                    conn,
                    city=city,
                    limit=limit,
                )
            )
        ids = list(dict.fromkeys(ids))[:limit]

        for candidate_id in ids:
            counters["considered"] += 1
            # Do not keep a database transaction open during a metered network request.
            with self.db.connection() as conn:
                anchor = self.repo.fsq_anchor(conn, candidate_id)
            if anchor is None:
                counters["missing_fsq_anchor"] += 1
                continue

            counters["api_calls"] += 1
            try:
                details = api.details(anchor.source_record_id)
            except FoursquarePlaceUnusableError:
                # A 2xx response without enough identity data is place-level inconclusive
                # evidence, not proof that the establishment closed. Record it and keep
                # auditing the remaining venues.
                counters["api_unusable"] += 1
                details = None
                verification = _unusable_verification(
                    anchor.source_record_id,
                    api.storage_policy,
                    lease_days,
                )
            else:
                if details is None:
                    counters["api_not_found"] += 1
                    verification = _not_found_verification(
                        anchor.source_record_id,
                        api.storage_policy,
                        lease_days,
                    )
                else:
                    verification = provider_verification(
                        details,
                        candidate_anchor=anchor,
                        storage_policy=api.storage_policy,
                        lease_days=lease_days,
                    )

            counter_key = {
                "pass": "passed",
                "fail": "failed",
                "inconclusive": "inconclusive",
            }[verification.outcome]
            counters[counter_key] += 1
            with self.db.connection() as conn:
                conn.execute(
                    "select pg_advisory_xact_lock(hashtext('paloma_candidate:' || %s))",
                    (candidate_id,),
                )
                current_anchor = self.repo.fsq_anchor(conn, candidate_id)
                if (
                    current_anchor is None
                    or current_anchor.source_record_id != anchor.source_record_id
                ):
                    counters["missing_fsq_anchor"] += 1
                    conn.rollback()
                    continue

                self._correlate(conn, candidate_id, current_anchor)
                links = self._validated_links(conn, candidate_id, current_anchor)
                if api.storage_policy == "contract":
                    if details is not None:
                        self.db.stage_source_record(conn, details)
                        identity = decide_identity(current_anchor, details)
                        if identity.action == "match":
                            self.repo.link_source(
                                conn,
                                candidate_id,
                                details,
                                confidence=identity.score,
                                method=f"provider_verification:{identity.reason}",
                                metadata={"features": identity.features},
                            )
                            links = self._validated_links(
                                conn, candidate_id, current_anchor
                            )
                    # The latest result supersedes older provider evidence, but a stale/missing
                    # provider ID is inconclusive and cannot withdraw the establishment.
                    self.repo.save_verification(conn, candidate_id, verification)

                existing = self.repo.verifications(conn, candidate_id)
                decision = self._decide_candidate(
                    conn,
                    candidate_id,
                    links,
                    existing
                    if api.storage_policy == "contract"
                    else [verification, *existing],
                    mode=mode,
                )
                if mode == "production":
                    decision = self._apply_candidate_observations(
                        conn, candidate_id, decision
                    )
                self.repo.save_evaluation(
                    conn,
                    candidate_id,
                    decision,
                    mode=mode,
                    mutate_candidate=mode == "production",
                    persist_snapshot=mode == "production",
                )
                conn.commit()

            counters["decisions"][decision.state] += 1
            results.append(
                {
                    "candidate_id": candidate_id,
                    "anchor_name": anchor.name,
                    "verification": verification.outcome,
                    "checks": verification.checks,
                    "attribute_availability": {
                        key.removeprefix("has_"): value
                        for key, value in verification.checks.items()
                        if key.startswith("has_")
                    },
                    "decision": decision.state,
                    "reason": decision.reason,
                    "field_coverage": _field_coverage(decision),
                }
            )
        counters["decisions"] = dict(counters["decisions"])
        return {**counters, "results": results}

    def reevaluate(
        self,
        *,
        city: str | None,
        limit: int,
        states: tuple[str, ...] | None = None,
    ) -> dict[str, int]:
        counters: defaultdict[str, int] = defaultdict(int)
        with self.db.connection() as conn:
            ids = self.repo.candidate_ids(
                conn,
                city=city,
                limit=limit,
                states=states,
            )
            for index, candidate_id in enumerate(ids, start=1):
                decision = self._evaluate_candidate(conn, candidate_id)
                counters[decision.state] += 1
                if index % 100 == 0:
                    conn.commit()
            conn.commit()
        return dict(counters)

    def refresh_candidate(self, candidate_id: str) -> dict[str, Any]:
        """Re-evaluate one identity and refresh it only if it was already materialized."""
        with self.db.connection() as conn:
            conn.execute(
                "select pg_advisory_xact_lock(hashtext('paloma_candidate:' || %s))",
                (candidate_id,),
            )
            candidate = conn.execute(
                """
                select candidate_state
                from ingest.catalog_candidates
                where id = %s::uuid
                for update
                """,
                (candidate_id,),
            ).fetchone()
            if candidate is None:
                raise ValueError(f"Unknown catalog candidate: {candidate_id}")

            publication = self.repo.materialized_publication(conn, candidate_id)
            decision = self._evaluate_candidate(conn, candidate_id)
            materialized = False
            if decision.state == "verified" and publication is not None:
                materialized = self.repo.materialize(conn, candidate_id)
                if not materialized:
                    conn.execute(
                        """
                        update public.establishments
                        set publication_state = 'suppressed',
                            publication_reason = %s,
                            publication_evaluated_at = now(),
                            updated_at = now()
                        where catalog_candidate_id = %s::uuid
                          and publication_state = 'published'
                        """,
                        (
                            f"materialization_guard_failed:{CATALOG_DECISION_VERSION}",
                            candidate_id,
                        ),
                    )

            final = conn.execute(
                """
                select c.candidate_state,
                       e.publication_state
                from ingest.catalog_candidates c
                left join public.establishments e on e.catalog_candidate_id = c.id
                where c.id = %s::uuid
                """,
                (candidate_id,),
            ).fetchone()
            conn.commit()

        publication_before = publication["publication_state"] if publication else None
        publication_after = final["publication_state"] if final else None
        if materialized:
            publication_action = (
                "refreshed" if publication_before == "published" else "republished"
            )
        elif publication_before == "published" and publication_after == "suppressed":
            publication_action = "suppressed"
        else:
            publication_action = "unchanged"
        return {
            "candidate_id": candidate_id,
            "candidate_state": final["candidate_state"] if final else decision.state,
            "decision_reason": decision.reason,
            "field_coverage": _field_coverage(decision),
            "publication_before": publication_before,
            "publication_after": publication_after,
            "publication_action": publication_action,
            "publication_mutated": publication_action != "unchanged",
        }

    def publish(self, *, release_id: str, limit: int) -> dict[str, Any]:
        counters: dict[str, Any] = {
            "release_id": release_id,
            "considered": 0,
            "published": 0,
            "skipped": 0,
            "expired_withdrawn": 0,
        }
        with self.db.connection() as conn:
            release, readiness = self.expansion_gate.arm(conn, release_id)
            available_slots = int(readiness["available_slots"])
            publish_limit = min(limit, available_slots)
            counters["manifest_sha256"] = self.expansion_gate.manifest.sha256
            counters["scope_cities"] = list(release.cities)
            counters["authorized_limit"] = release.maximum_new_publications
            counters["available_slots_before"] = available_slots
            counters["expired_withdrawn"] = self.repo.withdraw_expired(conn)
            ids = self.repo.unpublished_verified_candidate_ids(
                conn,
                cities=release.cities,
                limit=publish_limit,
                decision_version=CATALOG_DECISION_VERSION,
            )
            for candidate_id in ids:
                counters["considered"] += 1
                # Never trust a stored state at the write boundary. Source facts can change
                # after evaluation, and rule changes deliberately invalidate old versions.
                decision = self._evaluate_candidate(conn, candidate_id)
                if decision.state == "verified" and self.repo.materialize(conn, candidate_id):
                    counters["published"] += 1
                else:
                    counters["skipped"] += 1
            conn.commit()
        return counters

    def forecast_candidate(self, candidate_id: str, *, at: datetime) -> CatalogDecision:
        """Dry-run the production gate at a future instant; nothing is persisted.

        Revalidation can write link and review rows as a side effect, so the whole
        transaction is rolled back and only the decision leaves this method. Callers use it
        to warn before a lease lapses into a state that the current evidence cannot renew.
        """
        with self.db.connection() as conn:
            try:
                conn.execute(
                    "select pg_advisory_xact_lock(hashtext('paloma_candidate:' || %s))",
                    (candidate_id,),
                )
                return self._current_decision(conn, candidate_id, now=at)
            finally:
                conn.rollback()

    def _current_decision(
        self,
        conn,
        candidate_id: str,
        *,
        now: datetime | None = None,
    ) -> CatalogDecision:
        anchor = self.repo.fsq_anchor(conn, candidate_id)
        if anchor is not None:
            self.repo.refresh_candidate_anchor(conn, candidate_id, anchor)
            self._correlate(conn, candidate_id, anchor)
            links = self._validated_links(conn, candidate_id, anchor)
        else:
            links = self.repo.linked_sources(conn, candidate_id)
        return self._decide_candidate(
            conn,
            candidate_id,
            links,
            self.repo.verifications(conn, candidate_id),
            mode="production",
            now=now,
        )

    def _evaluate_candidate(
        self, conn, candidate_id: str
    ) -> CatalogDecision:
        decision = self._current_decision(conn, candidate_id)
        decision = self._apply_candidate_observations(conn, candidate_id, decision)
        self.repo.save_evaluation(conn, candidate_id, decision, mode="production")
        return decision

    def _apply_candidate_observations(
        self,
        conn,
        candidate_id: str,
        decision: CatalogDecision,
    ) -> CatalogDecision:
        if decision.state != "verified":
            return decision
        append_candidate_source_observations(conn, candidate_id)
        resolved = resolve_candidate_observations(
            conn,
            candidate_id,
            decision.resolved,
        )
        return replace(decision, resolved=resolved)

    def _decide_candidate(
        self,
        conn,
        candidate_id: str,
        links: list[LinkedSource],
        verifications: list[VerificationEvidence],
        *,
        mode: str,
        now: datetime | None = None,
    ) -> CatalogDecision:
        decision = decide_candidate(links, verifications, now=now, mode=mode)
        if (
            decision.state == "verified"
            and self.repo.has_blocking_match_review(conn, candidate_id)
        ):
            return CatalogDecision(
                state="needs_review",
                reason=(
                    "unresolved_exact_address_identity_conflict:"
                    f"{CATALOG_DECISION_VERSION}"
                ),
                reasons=("unresolved_exact_address_identity_conflict",),
                identity_confidence=decision.identity_confidence,
            )
        return decision

    def _candidate_for_anchor(
        self, conn, anchor: SourceRecord
    ) -> tuple[str, bool]:
        scored: list[tuple[float, str, SourceRecord, IdentityDecision]] = []
        for candidate_id, candidate_anchor in self.repo.candidate_matches(conn, anchor):
            decision = decide_identity(anchor, candidate_anchor)
            if decision.action == "match" and anchor.source != candidate_anchor.source:
                scored.append((decision.score, candidate_id, candidate_anchor, decision))
        scored.sort(key=lambda item: item[0], reverse=True)
        if scored and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.03):
            return scored[0][1], False
        return self.repo.create_candidate(conn, anchor), True

    def _correlate(
        self, conn, candidate_id: str, anchor: SourceRecord
    ) -> tuple[int, int]:
        matches: defaultdict[str, list[tuple[SourceRecord, IdentityDecision]]] = defaultdict(list)
        reviews: list[tuple[SourceRecord, IdentityDecision, str]] = []
        for record in self.repo.potential_sources(conn, anchor):
            decision = decide_identity(anchor, record)
            review_reason = _manual_review_reason(anchor, record, decision)
            if (
                decision.action == "match"
                and _types_compatible(anchor.primary_type_slug, record.primary_type_slug)
            ):
                matches[record.source].append((record, decision))
            elif review_reason is not None:
                reviews.append((record, decision, review_reason))

        linked_count = 0
        review_count = 0
        for source, ranked in matches.items():
            ranked.sort(key=lambda item: item[1].score, reverse=True)
            if source == "ca_abc":
                selected = ranked
            elif len(ranked) == 1 or ranked[0][1].score - ranked[1][1].score >= 0.03:
                selected = ranked[:1]
                reviews.extend(
                    (record, decision, decision.reason)
                    for record, decision in ranked[1:]
                )
            else:
                selected = []
                reviews.extend(
                    (record, decision, decision.reason)
                    for record, decision in ranked
                )
            for record, decision in selected:
                linked = self.repo.link_source(
                    conn,
                    candidate_id,
                    record,
                    confidence=decision.score,
                    method=decision.reason,
                    metadata={"features": decision.features},
                )
                if linked:
                    linked_count += 1
                else:
                    reviews.append(
                        (
                            record,
                            IdentityDecision(
                                "review",
                                decision.score,
                                "source_already_linked_to_another_candidate",
                                decision.features,
                            ),
                            "source_already_linked_to_another_candidate",
                        )
                    )

        for record, decision, reason in reviews:
            enqueued = self.repo.enqueue_match_review(
                conn,
                candidate_id,
                record,
                reason=reason,
                score=decision.score,
                evidence=_review_evidence(anchor, record, decision),
            )
            review_count += int(enqueued)
        return linked_count, review_count

    def _validated_links(
        self,
        conn,
        candidate_id: str,
        anchor: SourceRecord,
    ) -> list[LinkedSource]:
        """Recompute identity from current source values; old scores are never permanent."""
        validated = []
        for link in self.repo.linked_sources(conn, candidate_id):
            record = link.record
            if (
                record.source == anchor.source
                and record.source_record_id == anchor.source_record_id
            ):
                validated.append(link)
                continue
            if (
                link.match_method.startswith("reviewed_identity_exception:abc_premise")
                and _reviewed_abc_identity_allowed(anchor, record, anchor.city)
            ):
                validated.append(link)
                continue
            identity = decide_identity(anchor, record)
            types_compatible = _types_compatible(
                anchor.primary_type_slug, record.primary_type_slug
            )
            if types_compatible and identity.action == "match" and identity.score >= 0.96:
                self.repo.link_source(
                    conn,
                    candidate_id,
                    record,
                    confidence=identity.score,
                    method=f"revalidated:{identity.reason}",
                    metadata={"features": identity.features},
                )
                validated.append(
                    LinkedSource(
                        record,
                        identity.score,
                        f"revalidated:{identity.reason}",
                    )
                )
                continue
            review_reason = _manual_review_reason(anchor, record, identity)
            review_evidence = _review_evidence(anchor, record, identity)
            accepted = (
                self.repo.accepted_match_review(
                    conn,
                    candidate_id,
                    record,
                    reason=review_reason,
                    evidence=review_evidence,
                )
                if review_reason is not None
                else None
            )
            if accepted is not None:
                confidence = 0.99
                self.repo.link_source(
                    conn,
                    candidate_id,
                    record,
                    confidence=confidence,
                    method=f"manual_review:{accepted['id']}:{review_reason}",
                    metadata={
                        "review_id": accepted["id"],
                        "review_score": accepted["score"],
                        "evidence": review_evidence,
                    },
                )
                validated.append(
                    LinkedSource(record, confidence, f"manual_review:{review_reason}")
                )
                continue
            self.repo.enqueue_match_review(
                conn,
                candidate_id,
                record,
                reason=review_reason or f"link_no_longer_valid:{identity.reason}",
                score=identity.score,
                evidence=review_evidence,
            )
            self.repo.unlink_source(conn, candidate_id, record)
        return validated

    def resolve_match_review(
        self,
        review_id: int,
        *,
        resolution: str,
        reviewer: str,
        expected_city: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Resolve one human-reviewed conflict and immediately recompute its candidate."""
        with self.db.connection() as conn:
            candidate_id = self.repo.pending_match_review_candidate_id(conn, review_id)
            conn.execute(
                "select pg_advisory_xact_lock(hashtext('paloma_candidate:' || %s))",
                (candidate_id,),
            )
            # Refresh the prompt's evidence before resolving it. This upgrades legacy prompts
            # and means a later source/anchor change produces a different fingerprint and safely
            # reopens review.
            self._evaluate_candidate(conn, candidate_id)
            review = self.repo.pending_match_review(conn, review_id)
            anchor = self.repo.fsq_anchor(conn, candidate_id)
            if anchor is None:
                raise ValueError("A match review can only be resolved for an FSQ-anchored candidate")
            if expected_city is not None and anchor.city.casefold() != expected_city.casefold():
                raise ValueError(
                    f"Candidate city {anchor.city!r} does not match guardrail {expected_city!r}"
                )
            identity = decide_identity(anchor, review["record"])
            expected_reason = _manual_review_reason(anchor, review["record"], identity)
            valid_reasons = {expected_reason} if expected_reason is not None else set()
            # A high-scoring match can still be queued when one source produced multiple
            # plausible rows.  Its original identity reason remains a valid current prompt.
            if identity.action == "match":
                valid_reasons.add(identity.reason)
            expected_evidence = _review_evidence(anchor, review["record"], identity)
            evidence_changed = expected_evidence != review["evidence"]
            stale_rejection_is_safe = (
                resolution == "not_same_or_stale"
                and _review_identity_facts_match(review["evidence"], expected_evidence)
            )
            legacy_review_reason_is_safe = (
                stale_rejection_is_safe and identity.action == "review"
            )
            if (
                review["reason"] not in valid_reasons
                and not legacy_review_reason_is_safe
            ) or (
                review["reason"] in valid_reasons
                and evidence_changed
                and not stale_rejection_is_safe
            ):
                raise ValueError(
                    "Review evidence changed during refresh; use the newly queued review"
                )
            candidate_id = self.repo.resolve_match_review(
                conn,
                review_id,
                resolution=resolution,
                resolved_by=reviewer,
                note=note,
            )
            if resolution == "same_place":
                linked = self.repo.link_source(
                    conn,
                    candidate_id,
                    review["record"],
                    confidence=0.99,
                    method=f"manual_review:{review_id}:{review['reason']}",
                    metadata={
                        "review_id": review_id,
                        "review_score": review["score"],
                        "evidence": review["evidence"],
                    },
                )
                if not linked:
                    raise RuntimeError(
                        "Reviewed source is already owned by a different candidate"
                    )
            decision = self._evaluate_candidate(conn, candidate_id)
            conn.commit()
        return {
            "review_id": review_id,
            "resolution": resolution,
            "reviewer": reviewer.strip(),
            "candidate_id": candidate_id,
            "candidate_state": decision.state,
            "decision_reason": decision.reason,
            "publication_mutated": False,
        }

    def attest_candidate(
        self,
        candidate_id: str,
        *,
        reviewer: str,
        evidence_urls: tuple[str, ...],
        expected_city: str | None = None,
        outcome: str = "pass",
        venue_type: str | None = None,
        note: str | None = None,
        lease_days: int = 90,
    ) -> dict[str, Any]:
        """Append a bounded manual verification and re-evaluate privately."""
        with self.db.connection() as conn:
            conn.execute(
                "select pg_advisory_xact_lock(hashtext('paloma_candidate:' || %s))",
                (candidate_id,),
            )
            anchor = self.repo.fsq_anchor(conn, candidate_id)
            if anchor is None:
                raise ValueError(f"Unknown or non-FSQ catalog candidate: {candidate_id}")
            if expected_city is not None and anchor.city.casefold() != expected_city.casefold():
                raise ValueError(
                    f"Candidate city {anchor.city!r} does not match guardrail {expected_city!r}"
                )
            # Discovery may have staged fresher regulatory/open records after the candidate was
            # first materialized. Re-run the same conservative correlation before evaluating the
            # attestation; ambiguous or type-conflicting identities still go to review.
            self._correlate(conn, candidate_id, anchor)
            verification = manual_attestation(
                anchor,
                reviewer=reviewer,
                evidence_urls=evidence_urls,
                outcome=outcome,
                venue_type=venue_type,
                note=note,
                lease_days=lease_days,
            )
            self.repo.save_verification(conn, candidate_id, verification)
            decision = self._evaluate_candidate(conn, candidate_id)
            conn.commit()
        return {
            "candidate_id": candidate_id,
            "candidate_state": decision.state,
            "decision_reason": decision.reason,
            "verification_tier": decision.verification_tier,
            "attestation_outcome": verification.outcome,
            "verification_expires_at": verification.expires_at.isoformat(),
            "publication_mutated": False,
        }

    def observe_candidate_field(
        self,
        candidate_id: str,
        *,
        field_name: str,
        value: Any,
        reviewer: str,
        evidence_urls: tuple[str, ...],
        expected_city: str | None = None,
        note: str | None = None,
        lease_days: int | None = None,
    ) -> dict[str, Any]:
        """Append one reviewed atomic fact to a private candidate and re-resolve it."""
        with self.db.connection() as conn:
            conn.execute(
                "select pg_advisory_xact_lock(hashtext('paloma_candidate:' || %s))",
                (candidate_id,),
            )
            anchor = self.repo.fsq_anchor(conn, candidate_id)
            if anchor is None:
                raise ValueError(f"Unknown or non-FSQ catalog candidate: {candidate_id}")
            if expected_city is not None and anchor.city.casefold() != expected_city.casefold():
                raise ValueError(
                    f"Candidate city {anchor.city!r} does not match guardrail {expected_city!r}"
                )
            if self.repo.materialized_publication(conn, candidate_id) is not None:
                raise ValueError(
                    "catalog-observe-field is private-candidate-only; use the reviewed "
                    "contribution workflow for a published establishment"
                )
            observation = append_manual_candidate_observation(
                conn,
                candidate_id,
                field_name=field_name,
                value=value,
                reviewer=reviewer,
                evidence_urls=evidence_urls,
                note=note,
                lease_days=lease_days,
            )
            decision = self._evaluate_candidate(conn, candidate_id)
            conn.commit()
        return {
            **observation,
            "candidate_id": candidate_id,
            "candidate_state": decision.state,
            "decision_reason": decision.reason,
            "field_coverage": _field_coverage(decision),
            "publication_mutated": False,
        }

    def observe_candidate_manifest(
        self,
        manifest: CandidateObservationManifest,
        *,
        reviewer: str,
    ) -> dict[str, Any]:
        """Apply a reviewed, checked-in private field batch transactionally."""
        outcomes: list[dict[str, Any]] = []
        with self.db.connection() as conn:
            conn.execute(
                "select pg_advisory_xact_lock(hashtext(%s))",
                (f"paloma_candidate_manifest:{manifest.manifest_id}",),
            )
            for item in manifest.observations:
                conn.execute(
                    "select pg_advisory_xact_lock(hashtext('paloma_candidate:' || %s))",
                    (item.candidate_id,),
                )
                anchor = self.repo.fsq_anchor(conn, item.candidate_id)
                if anchor is None:
                    raise ValueError(
                        f"Unknown or non-FSQ catalog candidate: {item.candidate_id}"
                    )
                if anchor.city.casefold() != item.city.casefold():
                    raise ValueError(
                        f"Candidate city {anchor.city!r} does not match manifest "
                        f"guardrail {item.city!r}"
                    )
                if normalize_name(anchor.name) != normalize_name(item.candidate_name):
                    raise ValueError(
                        f"Candidate name {anchor.name!r} does not match manifest "
                        f"guardrail {item.candidate_name!r}"
                    )
                if self.repo.materialized_publication(conn, item.candidate_id) is not None:
                    raise ValueError(
                        "catalog-observe-manifest is private-candidate-only; use the "
                        "reviewed contribution workflow for a published establishment"
                    )
                observation = append_manual_candidate_observation(
                    conn,
                    item.candidate_id,
                    field_name=item.field_name,
                    value=item.value,
                    reviewer=reviewer,
                    evidence_urls=item.evidence_urls,
                    note=item.note,
                    lease_days=item.lease_days,
                    idempotency_key=(
                        f"{manifest.manifest_id}:{manifest.sha256}:"
                        f"{item.candidate_id}:{item.field_name}"
                    ),
                )
                decision = self._evaluate_candidate(conn, item.candidate_id)
                outcomes.append(
                    {
                        **observation,
                        "candidate_id": item.candidate_id,
                        "candidate_name": item.candidate_name,
                        "city": item.city,
                        "candidate_state": decision.state,
                        "field_coverage": _field_coverage(decision),
                    }
                )
            conn.commit()
        return {
            "manifest_id": manifest.manifest_id,
            "manifest_sha256": manifest.sha256,
            "observation_count": len(outcomes),
            "idempotent_replays": sum(
                bool(item.get("idempotent_replay")) for item in outcomes
            ),
            "observations": outcomes,
            "publication_mutated": False,
        }


def _types_compatible(left: str | None, right: str | None) -> bool:
    if not left or not right or left == right:
        return True
    if left in BAR_TYPES and right in BAR_TYPES:
        return True
    compatible = {
        frozenset({"brewery", "taproom"}),
        frozenset({"brewery", "brewpub"}),
        frozenset({"winery", "tasting_room"}),
        frozenset({"distillery", "tasting_room"}),
    }
    return frozenset({left, right}) in compatible


def _reviewed_abc_identity_allowed(
    anchor: SourceRecord,
    abc: SourceRecord,
    expected_city: str,
) -> bool:
    """Validate the narrow, human-reviewed FSQ-to-ABC premise exception."""
    if abc.source != "ca_abc" or abc.city.casefold() != expected_city.casefold():
        return False
    if abc.source_status != "open":
        return False
    metadata = abc.permitted_metadata
    if str(metadata.get("type_status") or "").strip().upper() != "ACTIVE":
        return False
    if str(metadata.get("license_or_application") or "").strip().upper().startswith(
        "APP"
    ):
        return False

    def address_core(value: str) -> tuple[str, ...]:
        suffixes = {
            "st",
            "ave",
            "blvd",
            "rd",
            "dr",
            "ln",
            "hwy",
            "pkwy",
            "way",
            "ct",
            "pl",
            "plz",
            "ter",
            "trl",
            "cir",
            "loop",
            "sq",
        }
        tokens = normalize_address(value).split()
        for index, token in enumerate(tokens):
            if token in suffixes:
                return tuple(tokens[: index + 1])
        return ()

    anchor_name = normalize_name(anchor.name)
    abc_name = normalize_name(abc.name)
    return bool(
        anchor_name
        and abc_name
        and (anchor_name == abc_name or anchor_name in abc_name or abc_name in anchor_name)
        and address_core(anchor.address)
        and address_core(anchor.address) == address_core(abc.address)
    )


def _manual_review_reason(
    anchor: SourceRecord,
    record: SourceRecord,
    identity: IdentityDecision,
) -> str | None:
    """Return the stable review reason for a plausible identity that cannot auto-link."""
    if _types_compatible(anchor.primary_type_slug, record.primary_type_slug):
        return identity.reason if identity.action == "review" else None
    if identity.action in {"match", "review"}:
        return f"type_conflict:{identity.reason}"
    return None


def _not_found_verification(
    fsq_place_id: str, storage_policy: str, lease_days: int
) -> VerificationEvidence:
    now = datetime.now(timezone.utc)
    return VerificationEvidence(
        verifier="fsq_premium",
        verifier_record_id=fsq_place_id,
        outcome="inconclusive",
        verification_tier="provider",
        checks={key: False for key in (
            "identity", "currently_operating", "public_access", "display_name", "venue_type"
        )},
        permitted_snapshot={},
        storage_policy=storage_policy,
        verified_at=now,
        expires_at=now + timedelta(days=lease_days),
    )


def _unusable_verification(
    fsq_place_id: str, storage_policy: str, lease_days: int
) -> VerificationEvidence:
    return _not_found_verification(fsq_place_id, storage_policy, lease_days)


def _review_evidence(
    anchor: SourceRecord,
    record: SourceRecord,
    decision: IdentityDecision,
) -> dict[str, Any]:
    """Persist the exact identity facts a human reviewed so unchanged prompts stay resolved."""

    def snapshot(item: SourceRecord) -> dict[str, Any]:
        return {
            "source": item.source,
            "source_record_id": item.source_record_id,
            "name": normalize_name(item.name),
            "address": normalize_address(item.address),
            "primary_type_slug": item.primary_type_slug,
            "latitude": item.latitude,
            "longitude": item.longitude,
            "source_status": item.source_status,
            "source_updated_at": (
                item.source_updated_at.isoformat() if item.source_updated_at else None
            ),
        }

    return {
        "features": decision.features,
        "anchor": snapshot(anchor),
        "record": snapshot(record),
    }


def _review_identity_facts_match(
    stored: dict[str, Any], current: dict[str, Any]
) -> bool:
    """Allow only identity-preserving refreshes for a stale-source rejection."""
    for side in ("anchor", "record"):
        stored_item = stored.get(side)
        current_item = current.get(side)
        if not isinstance(stored_item, dict) or not isinstance(current_item, dict):
            return False
        for field in ("source", "source_record_id", "name", "address", "primary_type_slug"):
            if stored_item.get(field) != current_item.get(field):
                return False
    return True


def _field_coverage(decision: CatalogDecision) -> dict[str, bool]:
    resolved = decision.resolved
    return {
        field: resolved.get(field) not in (None, "", [], {})
        for field in (
            "name",
            "primary_type_slug",
            "address",
            "latitude",
            "longitude",
            "phone_e164",
            "website_url",
            "neighborhood",
            "hours",
            "price_level",
            "setting_slugs",
            "cover_image_url",
        )
    }
