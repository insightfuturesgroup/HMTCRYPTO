# Tiered verification for stable production releases

> **Owner decision — 2026-12-02 — Decision-maker: Product Owner**
> The platform is stable. Repeated complete offline suite runs and complete PostgreSQL acceptance runs (45-55 min) are no longer required on every PR, every push to main, or before every rollout. Basic hygiene checks are the standard gate.

> **Owner deployment decision — 2026-12-03 — Decision-maker: Product Owner**
> Successful releases must not deliberately pause trading or repeat qualification. The deployment preserves the exact active-or-disabled runtime mode and gates. Operators use the frontend global entry disable for an incident.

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

An ordinary push to `main` reruns bounded backend hygiene, migration safety, UI,
conditional targeted PostgreSQL acceptance, and deployment-shape checks. A PR
with unavailable dependency data runs a bounded fail-closed regression set; it
does not expand to a complete suite.

PostgreSQL acceptance is required only when the classifier reports
`pg_relevant=true` or the diff touches a carve-out below. The classifier must
fail closed: an unknown, incomplete, or uncertain result is a carve-out.

The live workflow has no scheduled or manual complete-suite path. Complete
offline and complete PostgreSQL suites are not routine release gates. Focused
PostgreSQL acceptance remains mandatory when `pg_relevant=true`.

## Conservative carve-outs

The classifier sets `pg_relevant=true` and the focused PostgreSQL modules must be
green when a change touches:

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

Live dispatch remains governed by the saved qualification, risk limits, account
gate and global gate. A release does not clear or reopen them and does not impose
a new elapsed-time qualification window.

Accepted residual risk: a defect outside the bounded selection may reach rollout.
Compensating controls are fail-closed classification, focused safety checks,
conditional PostgreSQL acceptance, deployment health checks, preserved gates,
frontend emergency disable, and rollback. Risk owner: **Product Owner**. Updated:
**2026-12-03**.

## Preconditions

- [ ] **status: not yet confirmed** — branch protection requires the hygiene,
      conditional PostgreSQL, UI, and deployment-shape checks.
- [ ] **status: not yet confirmed** — branches must be up to date before merge,
      or a merge queue must ensure the merged commit is the tested commit.
- [ ] **status: not yet confirmed** — rollback is rehearsed and completes in
      minutes. Last rehearsal date: **not recorded**.
- [ ] **status: not yet confirmed** — a loud notification reaches the owner when
      a required hygiene or deployment run fails.

## Current enforcement

`verify.yml` implements bounded hygiene and affected checks, emits
`pg_relevant`, runs the five focused PostgreSQL modules only when relevant, and
contains no complete-suite schedule or fallback. UI verification currently runs
for every ordinary release rather than only UI diffs; this is intentionally more
conservative than the target. Immutable image admission accepts PostgreSQL as
either successful (relevant) or skipped (not relevant).
