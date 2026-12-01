# Scoped realtime display release — 2026-12-01

Release candidate: `387095e3b4260ec4ab182ec2d1265917a6e86f8a`.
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
