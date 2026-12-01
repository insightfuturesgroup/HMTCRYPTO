# Reviewed targeted release recovery — 2026-12-01

The owner authorized no further full-suite run for this recovery. This is an
explicit manual exception, not an automatic fast-release policy. Automatic PR,
push, nightly and normal manual verification behavior is preserved.

Baseline: green PR #3 run 46552448874 at
`0fafadd5f026560b6ccde7867db09f6808d720f2`. Backend, affected tests, PostgreSQL
acceptance, UI and deployment-shape all passed. The subsequent main full run
failed one SQLite cancellation test. A 1.1-second fake backend delay reproduced
its one-second timeout. The test now uses normal worker budgets and adds a
separate strict timeout/no-duplicate-resume regression. The original CI cause
cannot be proven from its suppressed traceback; production code is unchanged.

Recovery checks the entire tree against the fixed green baseline. Only the
six named test/admission/document files in `tools/release_recovery.py` may differ.
Any source, UI, migration, manifest, dependencies, deployment configuration or
operator script difference blocks recovery. Failed/missing baseline evidence
also blocks recovery. No mutable user-selected baseline or test list is accepted.

RUN ON: operator Mac; folder: repository checkout. No secret prompts; existing
GitHub CLI login supplies read/write GitHub authorization.

1. Publish the recovery branch with `[skip ci]` in the commit/PR merge message to
   avoid the automatic full run explicitly declined by the owner. Do not interpret
   skipped checks as success. Manually dispatch the existing verification workflow:
   `gh workflow run verify.yml --ref release/targeted-recovery -f targeted_recovery=true`.
2. Expected: exact baseline evidence, lint, fixed kill-worker and deployment
   regression tests, mandatory offline safety tests, deployment-shape, JUnit.
   On failure stop; do not use the deploy override. Never rerun the full suite.
3. After review/merge, manually verify the exact main SHA the same way using
   `--ref main`. The branch result cannot stand in for the merged commit.
4. After successful exact-SHA evidence, dispatch `build-arm64-ecr.yml` on main
   with `release_sha` and `recovery_run_id` set to that commit and verification run.
   The build rechecks baseline identity, unchanged tree and all required recovery
   jobs. The usual main ancestry, OIDC, immutable digests and deployment guards
   still apply. No migration or trading gate change is included.

Failure reporting: job name, test IDs/counts or fixed PASS/FAIL lines only; never
credentials or raw server configuration. Targeted success does not close other
go-live blockers or authorize live dispatch. No 5-minute runtime is promised.
