# Scoped realtime display release — 2026-12-01

Release candidate: `ec458c341408d5d9537c99460c3d0189799f61b5`.
Scope: dedicated public trade/book/mark display, timestamp-aware merging and
separate Last trade/Mark labels. See [implementation evidence](REALTIME_QUOTES.md).
This is separate from PR6's exact-tree exception; its guard remains unchanged.

The owner requested this streaming fix and deployment on 2026-12-01, with the
existing no-full-suite constraint. This new bounded profile implements that
request; PR6's earlier approval and immutable guard are not reused to admit new
source. Deployment still requires successful exact merged-SHA targeted evidence.

The manual `realtime_recovery=true` verification profile pins this application
tree, verifies the original green baseline and exact previous deployed run
46614905772 at `f3261122858d9656aa8c386d98dd3cc39e5d4197`, then runs existing
targeted recovery/market/admission tests, new fast-feed/parser tests and mandatory
offline safety tests in Python 3.13.10 containers without network access.
UI typecheck/lint, component/merge tests and production build remain required.
No full-suite or PostgreSQL service is added to this profile.

Only verify/build workflows, this document, `tools/realtime_release.py` and its
unit tests may differ from the candidate afterward. Application, migrations,
manifests, dependencies, gate defaults, environment and operator scripts cannot.
The new helper reuses the existing exact-SHA successful-job evidence validation;
missing, duplicate, skipped or failed required jobs reject release.

Scan before pushing; do not push onto a ref with CI in flight. Use `[skip ci]`
for this branch/merge to avoid the unwanted full-suite fallback. A skip is not
verification. Run targeted verification on the branch, then on the exact merged
main SHA. Do not merge while another main run is in flight. Build with that
successful `realtime_run_id` and exact `release_sha`. Main ancestry, GitHub OIDC,
immutable digests and existing bounded rollout/rollback are unchanged.

Verify all six services, API/HTTPS health, exact running SHA/digests and public
quote cadence after deployment. Keep trading/dispatch gates closed. This release
does not replace the missing failure-drill report or authorize trading activation.

## Scheduled-main failure and focused repair

Run 46617345653 on the prior deployment finished with 12,208 passed, two failed,
zero errors and six skipped. It remains failed; it is not claimed as green evidence.
The architecture manifest omitted `test_market_events.py` and
`test_market_release.py`; both are now explicitly included, without changing its
set-equality or size assertions.

The PAPER SQLite recovery test released a blocked action and immediately started
another writer to claim recovery. The CI traceback suppresses the underlying driver
cause. An isolated baseline passed, but a controlled overlapping-write experiment
reproduced the same recovery assertion failure and captured SQLite locking. The
fixture now waits for the fake action's committed completion before resuming. Its
bounded initial timeout, IDLE-before-expiry, single backend call and ADVANCED recovery
assertions are unchanged. Cleanup drains the fake action before closing its database.
This is test synchronization, not a production retry or timeout change, and is not
proof of a production PostgreSQL defect or of live trading readiness.

The focused architecture and full kill-worker module checks pass (20 tests). Both
failed modules now run in the exact-SHA targeted release profile. The candidate was
repinned to include these exact test fixes; no runtime file changed in this repair.
Do not rerun the full suite for this scoped release or bypass the new focused checks.
