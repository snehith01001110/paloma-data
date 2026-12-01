# Production pipeline operations

The catalog uses two execution planes with one database control plane:

```text
GitHub Actions                         Managed container job
CI, deploy, bulk source snapshots     Frequent queue draining and retries
               \                       /
                ingest.pipeline_* + pgmq
                         |
                reviewed Python handlers
                         |
          private evidence -> verified catalog
```

GitHub Actions remains the initial worker runtime and the manual recovery path. Before adding
more Bay Area jurisdictions, run the same container as a managed job on a short schedule. No
Kubernetes cluster or second implementation is required.

Both the GitHub runner and container install from the committed `uv.lock`; dependency resolution
does not drift between scheduled runs.

## Safety contract

- `pgmq.q_paloma_pipeline` and its archive are private and have RLS enabled with no client
  policies. They are not exposed through `pgmq_public` or the Data API.
- Workers connect as `paloma_ingest`, never `postgres` or `service_role`.
- Only fixed job handlers are dispatchable. Queue payloads cannot execute shell commands or name
  arbitrary Python functions.
- `candidate_refresh` can refresh, republish, or suppress an establishment that was already
  materialized. It cannot publish a new candidate. New publication requires a matching immutable
  release authorization, a healthy `expansion-status`, the explicit CLI confirmation, and the
  database trigger at the final write boundary.
- Candidate refresh owns identity, verification, and publication state. Once the rights-aware
  field resolver has projected canonical attributes, rematerialization preserves that projection
  (including intentional `NULL` values) so routine identity refreshes cannot erase or resurrect
  independently resolved phone, website, neighborhood, hours, price, or setting values.
- Verified private candidates and public establishments share one append-only observation ledger.
  Exactly one entity scope is set on each observation; the candidate UUID becomes the establishment
  UUID at first materialization, so evidence does not need to be copied or rewritten.
- Candidate phone and website projections require two independent upstream origins unless a named
  reviewer recorded a first-party atomic fact. Provider cache payloads remain physically separate
  and cannot flow into the durable ledger unless the source policy grants retention rights.
- Each job has an active deduplication key, a visibility lease, bounded attempts, immutable
  attempt records, exponential retry, and a terminal dead-letter state.
- Provider network requests do not hold an open database transaction. Provider response-retention
  rules remain unchanged.

## Apply and verify

Apply every checked-in Supabase migration before starting a worker. Then run:

```bash
paloma-data pipeline-status
paloma-data pipeline-enqueue-catalog --city "San Francisco" --limit 5000
paloma-data pipeline-worker --drain --max-jobs 5000 --fail-on-error
paloma-data pipeline-status
paloma-data catalog-status
```

The default refresh scope is published establishments only. Add `--include-suppressed` for an
explicit recovery/republication pass. The first command should report an empty queue. The completed
logical run should have no dead jobs, and the public catalog should still satisfy all verification
invariants.

To reevaluate private candidates without authorizing publication:

```bash
paloma-data pipeline-enqueue-catalog --include-unpublished --limit 50000
paloma-data pipeline-worker --drain --max-jobs 50000 --fail-on-error
```

## Managed worker contract

Build the repository `Dockerfile` once and run that immutable image with:

```text
pipeline-worker --enqueue-maintenance --drain --max-jobs 5000 --batch-size 1 \
  --idle-timeout-seconds 120 --fail-on-error --report-catalog-health
```

`--enqueue-maintenance` queues due lease renewals and the expiry sweep before draining, and
`--report-catalog-health` logs the structured `catalog_health` event used for alerting. Both keep
lease continuity independent of the GitHub schedule.

`deploy/cloud-run/worker-job.yaml.example` is the reviewed Cloud Run starting point. It deliberately
contains project, image-digest, service-account, and secret placeholders because selecting a
billable cloud project is an owner decision.

Required secret:

- `SUPABASE_DB_URL`: a scoped `paloma_ingest` connection, preferably through the appropriate
  Supavisor endpoint for the runtime network. Store it in the compute provider's secret manager.

Optional secrets are needed only by enabled handlers:

- `YELP_API_KEY` for `provider_links_sync`;
- FSQ bulk/API settings for separate snapshot or licensed-verification jobs.

Start with one scheduled task and claim one job at a time. Increase to two to four tasks only after
measuring queue age, database connection use, provider quotas, and duplicate-review rates. The
database lease and deduplication rules make horizontal workers safe. Keep the claim batch at one
unless the worker implementation also processes or renews every claimed job concurrently.

The managed scheduler invokes the worker at 03:00 and 15:00 UTC. A drain invocation exits when the
queue is empty, so the runtime scales to zero. The queue remains durable between invocations;
on-demand runs are available for urgent corrections. Increase frequency only if measured queue
latency or product requirements justify the added executions.

Bulk ABC, DataSF, FSQ OS, and neighborhood snapshots remain separate container jobs because they
have snapshot-level completeness semantics. Do not split a complete source snapshot into
independent record jobs unless the finalizer can prove every partition completed before absence
reconciliation.

## Maintenance and expansion scheduling

While catalog expansion is paused, the checked-in GitHub workflow has a single daily trigger.
Separate cron entries shared one concurrency group, and GitHub keeps only one pending run per
group, so overlapping schedules cancelled maintenance. Instead `paloma-data maintenance-plan`
selects what is due from each source's last successful snapshot:

1. Regulatory evidence (ABC and DataSF) when either snapshot is older than 60 hours.
2. FSQ OS (when configured), Overture, Wikidata, and civic boundaries when their snapshot is older
   than 29 days, followed by open-attribute enrichment. Nothing new is discovered or published.
3. Metered work only on the first UTC day of the month: licensed verification of the existing
   cohort when contractually configured, and the bounded Yelp business-ID sync.
4. Every day: resolve fields, queue a full cohort refresh after any new evidence, queue lease
   renewals and the expiry sweep, expose the hours re-verification queue, and report coverage.

Every task runs even when an earlier one fails, and the job fails at the end with an annotation
naming each failed step. A failed source is therefore retried the next day, and it can never
prevent lease renewal or the sweep. Afterward, `live-details-health --require-healthy` and
`catalog-health --require-healthy` run even if maintenance failed.

Scheduled publication stays disabled. The managed worker drains all queued work every 12 hours,
and the maintenance workflow retains `queue-work` only as disaster recovery. Expansion has no
schedule: its separate GitHub workflow uses the `catalog-expansion` environment and a versioned
release ID.

The expansion manifest is currently marked `development`, which permits one healthy UTC refresh
week. Before production launch, set the phase to `production` and restore the two-week minimum;
manifest validation rejects a production configuration below two weeks and the changed manifest
hash invalidates previous authorizations.

## Catalog continuity

A published establishment stays visible only while its verification lease is current
(`open_evidence` 45 days, `manual` 90 days). Continuity rests on three rules:

- **Renew early.** Each worker execution queues a `candidate_refresh` for every publication whose
  lease has 14 days or less of runway, and for rows withdrawn by lease expiry in the last 90 days.
  Renewal re-decides each identity from evidence already in Postgres, so it does not wait for any
  upstream download. An `open_evidence` lease is extended whenever the evidence still holds.
- **Re-decide before withdrawing.** The `catalog_sweep` job re-decides each lapsed publication
  first, so a lease that current evidence can still renew (for example, an expired manual
  attestation whose open-evidence rule holds) is extended without a gap. Anything still lapsed is
  then withdrawn, so the sweep stays fail-closed.
- **Alert on outcomes.** `catalog-health` checks results rather than any single job, so it catches
  a failing source, a stopped scheduler, or a broken worker image alike.

Venues outside the open-evidence rule (wineries, breweries, tasting rooms, distilleries, and bars
operating under restaurant licenses) depend on a human `manual` attestation. A passing attestation
carries forward in 45-day leases while the evidence it reviewed is unchanged:

- the same FSQ OS identity is still open, consumer-facing, free of hard-negative flags, and current;
- its normalized name and address still equal the reviewed ones;
- every other hard gate still passes, including an exact ACTIVE ABC license compatible with the
  reviewed venue type;
- no identity override was used, no later review failed, and the human review is under a year old.

The reviewed time stays the human review time; the decision records
`manual_attestation_continued`. A carried lease takes over only when it extends the current lease,
so renewal happens before a 90-day attestation lapses. When any condition fails, or a year after
the review, the venue needs re-attestation through the `attest` workflow action. `catalog-health`
forecasts every manual and provider lease at its expiry and reports the ones current evidence
cannot renew as `leases_at_risk` two weeks ahead.

`catalog-health` is unhealthy when any of these holds:

| Problem | Meaning |
| --- | --- |
| `source_stale:<source>` | the last successful snapshot is older than the expansion manifest's freshness contract |
| `renewal_overdue:<n>` | an `open_evidence` lease has under 7 days of runway, i.e. about 14 renewal attempts failed |
| `leases_at_risk:<n>` | a manual or provider lease expires within 14 days and current evidence cannot renew it |
| `expired_unswept:<n>` | a publication is still visible more than 25 hours after its lease lapsed |
| `lapsed_24h:<n>` | publications were withdrawn by lease expiry in the last 24 hours |
| `mass_suppression_24h:<n>` | more than 10% (and more than five) of publications were suppressed in 24 hours |
| `no_published_establishments` | the consumer catalog is empty |
| `forecast_errors:<n>` / `health_check_failed` | the check itself could not complete |

Run the workflow's `catalog-health` action for the full report, including the at-risk venues.

## Alerts and operating thresholds

Alert when any of these conditions is true:

- `jobs_dead_24h > 0`;
- the oldest queued job is older than 36 hours, or three full worker schedules
  interval for a bulk job;
- a logical run finishes `partial` or `failed`;
- a running lease remains expired after two worker invocations;
- the verified publication count falls unexpectedly or an invariant-risk counter becomes nonzero.
- `live-details-health` is unhealthy or reports fewer eligible than expected publications.
- the worker logs `catalog_health` with `healthy=false` (see [catalog continuity](#catalog-continuity)).

Use `paloma-data pipeline-status` for queue/run state, `paloma-data catalog-status` for catalog
truth and completeness, and `paloma-data catalog-health` for lease continuity and source freshness. Retry a dead job by enqueueing a new reviewed request; do not edit queue
tables or job states directly.

## Capacity model

Capacity planning targets—not current catalog estimates—are:

- 25,000 published establishments;
- 250,000 source identities;
- 10 million field claims.

Scale workers from measured queue age. Scale Postgres indexes, claim batch size, and retention from
measured row counts. Archived queue messages are retained for 30 days; completed logical runs,
jobs, and attempts are retained for 180 days by the database maintenance job.
