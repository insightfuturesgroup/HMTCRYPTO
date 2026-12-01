# Scoped market/UI release — owner decision 2026-12-01

The owner explicitly approved targeted verification instead of another full suite for
application commit `67e4af15d6e1feebfa60b6d737c866ce3afcb70d`. This is a new, separate
exception; the previous identical-application recovery remains unchanged.

The application tree must exactly match that commit. Only five release-plumbing files
may differ afterward: verify/build workflows, `tools/market_release.py`, its unit tests,
and this document. No further application, migration, manifest, dependency, environment,
or operator-script change is admitted. The guard verifies ancestry, the original green
PR baseline and the prior exact-SHA deployed release evidence.

Before publishing: scan all changed/new files and outgoing commits for secrets and
identifiers, verify frozen migrations and inspect current CI state. Use `[skip ci]` on
the release-plumbing and merge commits to honor the explicit no-full-suite instruction;
skipped jobs are not evidence. Keep the unrelated draft CI-optimization PR separate.

Manually run `verify.yml` on the branch with `market_recovery=true`. Required jobs:
event-policy, targeted-recovery (Python 3.13.10 lint, frozen hashes, existing targeted
regressions, market/manual-admission/qualification tests and mandatory offline safety),
targeted-market-ui (TypeScript, lint, focused component tests and production build), and
deployment-shape. No full pytest suite or PG service is run by this manual profile.

After all required jobs pass, merge the reviewed branch and repeat verification on the
exact merged main SHA. Build ARM64 images using `build-arm64-ecr.yml` with `release_sha`
and `market_run_id`. The build rejects missing, skipped, duplicated or failed jobs and
SHA mismatches. Existing main ancestry, OIDC, immutable image digests, rollout and rollback
remain enforced. Normal release admission is unchanged.

This exception authorizes deployment only, not qualification evidence fabrication or
trading activation. Keep all trading gates closed throughout rollout. Before enabling
mapped TradingView execution, verify `HMT_TRADINGVIEW_ONLY=true` in the new API runtime,
review any queued manual intents/GTTs, obtain the reviewed failure-drill bundle, and run
the existing qualification procedure. Current read-only checks pass the 60-minute stream
and reconciliation continuity requirements, but no qualified record has been created.

Report final merged SHA, test counts, image/build/deploy run, HTTP health, measured quote
latency and gate states. Failed checks stop rollout. Never print secrets or raw server logs.
