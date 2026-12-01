# FAST RELEASE GATE, tiered

Decision date: 2026-11-30. The owner approved eligible hotfix release after green
PR verification, replacing the requirement that every release wait for the full
main suite. Deployment in 3–5 minutes is a target, not a measured guarantee.
The observed complete main PostgreSQL job took 74m13s. Full main verification
remains a mandatory post-merge detector. This document does not enable deployment:
the existing release workflow still requires successful full main verification.

## Eligibility

### Test selection amendment — 2026-12-01

The owner approved risk-based PR testing, not a changed-line-count threshold.
Documentation-only PRs skip application tests. UI-only PRs run UI type checks,
lint, tests and build, without Python or PostgreSQL tests. Mixed changes retain
all applicable checks. Documentation in source/package-data directories and
changes to this policy are not treated as documentation-only exemptions.

Backend PRs retain dependency-selected tests and mandatory safety tests. Database,
authentication, credentials, trading and uncertain changes retain full relevant
coverage; SQL strings and dynamic loading force the offline fallback. PostgreSQL
classification remains conservative: no backend source path is exempt yet.
The UI suite is currently run in full rather than introducing an unverified UI
dependency selector.

Keep cache reuse: a missing testmon cache still requires the offline fallback.
There is no separate cache-warming job. The nightly full verification remains a
mandatory detector and refreshes caches as a by-product, not a release prerequisite.
Full post-merge verification remains unchanged. No deployment workflow or
branch-protection setting is changed by this amendment.

Require backend, affected-tests (including mandatory `-m safety`), UI when
relevant, PostgreSQL acceptance when relevant, and deployment-shape checks.
Require the tested integration result; never substitute a green earlier commit.

The following MUST wait for successful full main verification:

- Migrations, schema manifests, frozen manifests and their integrity tooling.
- Signing, keys, hashing, canonical serialization and durable record formats.
- Changes that write data irreversibly.
- Any uncertain or fail-closed classifier result, including release-policy changes.

Initial conservative crypto path list — **owner review required**:

```
src/hmt_crypto/api/security.py
src/hmt_crypto/api/platform_auth.py
src/hmt_crypto/api/platform_api.py
src/hmt_crypto/api/secret_store.py
src/hmt_crypto/api/*session*.py
src/hmt_crypto/exchange/**
src/hmt_crypto/persistence/**
```

This is an editable policy inventory, not proof that all other files are safe.
Unclassified signing, hashing, serialization or irreversible-write behavior must
remain wait-for-full until reviewed and added to the inventory.

## Owner prerequisites

- [ ] **status: not yet confirmed** — Protect main with required checks named
  backend, affected-tests, ui, postgres-acceptance and deployment-shape.
- [ ] **status: not yet confirmed** — Require up-to-date branches or a merge queue.
  Validate the proposed integration result; up-to-date branches alone do not
  guarantee an identical merge SHA.
- [ ] **status: not yet confirmed** — Rehearse rollback and record the elapsed time.
- [ ] **status: not yet confirmed** — Configure a loud failure alert for full main
  verification through GitHub notifications, email or an owner-managed chat
  integration. No webhook or secret is configured by this change.

Rollback rehearsal: record the known-good release SHA and image digests, restore
that release using the reviewed deployment procedure, verify all services and
HTTPS health, and record the result. Image rollback does not reverse schema or
data changes; those require their own recovery assessment.

Last rehearsal date: **not recorded**. Duration: **not measured**.

## Operation

Do not deploy another hotfix while the post-merge detector is pending unless
urgent; record the urgency and responsible owner. If that detector fails after
deployment, roll back first, then investigate.

**Hard review gate:** review this policy before enabling live dispatch, permitting
production writes, or opening the qualification gate.

Cold or incompatible testmon data selects the complete offline fallback, observed
at 42m40s (approximately 43 minutes). A fast classification does not promise fast
completion. Nightly full main verification refreshes testmon data only on success.

Follow-up: capture `--durations=30` from the full PostgreSQL suite and optimize
measured bottlenecks without removing coverage or safety assertions. Do not add
xdist until fixture and testmon compatibility has separate evidence.
