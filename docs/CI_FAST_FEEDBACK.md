# Tiered verification for stable production releases

> **Owner decision — 2026-12-02 — Decision-maker: Product Owner**
> The platform is stable. Repeated complete offline suite runs and complete PostgreSQL acceptance runs (45-55 min) are no longer required on every PR, every push to main, or before every rollout. Basic hygiene checks are the standard gate.

## Target policy

Every pull request must pass the basic-hygiene gate on its reviewed commit:

- Ruff format and check;
- mypy;
- public identifier guard;
- frozen schema-manifest guard;
- migration safety regressions;
- mandatory `-m safety` tests;
- dependency-selected affected tests using testmon;
- deployment-shape verification; and
- UI checks when `ui/` changes.

An ordinary push to `main` does not repeat the potentially complete offline
affected-test fallback. It reruns backend hygiene, mandatory migration safety,
UI, targeted PostgreSQL acceptance, and deployment-shape checks. The reviewed
PR remains the affected-test evidence for the merged tree.

PostgreSQL acceptance is required only when the classifier reports
`pg_relevant=true` or the diff touches a carve-out below. The classifier must
fail closed: an unknown, incomplete, or uncertain result is a carve-out.

The complete offline and PostgreSQL suites are detectors, not routine release
gates. They run nightly at **02:00 Asia/Kolkata (20:30 UTC)** and on manual
full dispatch. The `hygiene_release` manual dispatch runs the same targeted
release checks as an ordinary main push and explicitly does not select the
complete suite. A normal rollout requires the most recent scheduled complete run to
be green within **7 days**. The window is owner-editable. A failed scheduled
run blocks further non-hotfix rollouts until resolved or the owner records a
dated exception with scope, reason, compensating controls, and expiry.

## Full-suite carve-outs

The complete suites must be green before rollout when a change touches:

- `migrations/**`, `alembic.ini`, schema manifests, or the frozen manifest;
- an irreversible data write or destructive persistence behavior;
- a classifier fail-closed or uncertain result; or
- owner-reviewed crypto code:
  - `src/hmt_crypto/exchange/delta/{signer,http_headers,private_ws_auth,wire_json,wire_schemas,private_write_wire}.py`
  - `src/hmt_crypto/exchange/_credential_*.py`
  - `src/hmt_crypto/exchange/{credentials,credential_provider}.py`
  - `src/hmt_crypto/api/{secret_store,security,live_submission}.py`
  - `src/hmt_crypto/persistence/{api_audit_codec,api_audit_keys,api_audit_payload_codec,payloads}.py`
  - `src/hmt_crypto/oms/client_order_id.py`

The crypto list is **pending owner review** and remains owner-editable.

## Hard review gate and residual risk

This policy **MUST** be reviewed before live dispatch is enabled, before
production writes are allowed, or before the qualification gate is opened.
The decision is justified for the current state because live dispatch is
disabled, production writes are forbidden, and the qualification gate is
closed.

Accepted residual risk: a defect in code classified not-PG-relevant may reach
rollout and be caught only by the next scheduled run. Compensating controls are
the nightly complete run, fail-closed classification, focused safety checks,
deployment health checks, and rollback. Risk owner: **Product Owner**. Accepted:
**2026-12-02**.

## Preconditions

- [ ] **status: not yet confirmed** — branch protection requires the hygiene,
      conditional PostgreSQL, UI, and deployment-shape checks.
- [ ] **status: not yet confirmed** — branches must be up to date before merge,
      or a merge queue must ensure the merged commit is the tested commit.
- [ ] **status: not yet confirmed** — rollback is rehearsed and completes in
      minutes. Last rehearsal date: **not recorded**.
- [ ] **status: not yet confirmed** — a loud notification reaches the owner when
      a scheduled complete run fails.

## Pending workflow alignment

**Current enforcement partially differs from this target policy.** `verify.yml` now
runs complete verification only on the nightly schedule and manual dispatch;
ordinary pushes to `main` use the hygiene/targeted path. It still
runs all five PostgreSQL acceptance modules and the UI job on every ordinary PR;
its classifier does not emit `pg_relevant`; and a missing testmon cache or full
classification selects the complete offline fallback. `build-arm64-ecr.yml` currently requires a successful exact-SHA
`main` push verification with a green `postgres-acceptance` job before image
publication. No control in this document is claimed to exist until the workflow
implements it.

A separate follow-up PR should emit `pg_relevant`, run PostgreSQL only for
PG-relevant/carve-out changes, and align immutable image admission with the new
tiered gate.
