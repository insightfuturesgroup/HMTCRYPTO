# Ops-3: operational audit-payload retention

This installs one bounded Supabase Cron database job. It does not open gates,
touch Delta credentials, expose payloads, or grant the runtime/browser roles any
new privilege. Run only after the migration head and ops-2b retention-role
verification are green.

## Dry-run

RUN ON: Mac VS Code terminal.

FOLDER: `cd ~/HMT_Hitashi/HMTCRYPTO-fixes`

PROMPTS:

- Session pooler hostname: Supabase Dashboard → Connect → Session pooler; host only.
- Project reference: the 20-letter project reference from Project Settings.
- CA path: press Enter for `~/hmt-secrets/supabase-ca.crt`.
- Database owner password: the Mumbai `postgres` owner entry in the password manager.

COMMAND:

```bash
HMT_PYTHON_BIN=~/hmt-venv-3.13.10/bin/python \
  bash ops/mac/03_configure_audit_retention.sh --dry-run
```

EXPECTED OUTPUT: prerequisite PASS lines and `DRY RUN: read only`; no job change.

SAFE FAILURE TO SHARE: only the final fixed `STOP: audit retention dry-run failed` line.

## Apply

RUN ON: Mac VS Code terminal.

FOLDER: `cd ~/HMT_Hitashi/HMTCRYPTO-fixes`

PROMPTS: the same four hidden values, followed by the visible confirmation `APPLY`.

COMMAND:

```bash
HMT_PYTHON_BIN=~/hmt-venv-3.13.10/bin/python \
  bash ops/mac/03_configure_audit_retention.sh --apply
```

EXPECTED OUTPUT: the exact bounded job is installed or already exact; no application,
browser, runtime, table, or gate privilege changes.

SAFE FAILURE TO SHARE: only `STOP: audit retention apply failed; diagnostics suppressed`.

## Verify

Wait two minutes after the first apply so a scheduled run can finish.

RUN ON: Mac VS Code terminal.

FOLDER: `cd ~/HMT_Hitashi/HMTCRYPTO-fixes`

PROMPTS: the same four hidden values.

COMMAND:

```bash
HMT_PYTHON_BIN=~/hmt-venv-3.13.10/bin/python \
  bash ops/mac/03_configure_audit_retention.sh --verify
```

EXPECTED OUTPUT: exact schedule/command/database/owner/active-state PASS, a successful run
within three minutes, and no expired payload backlog. `SKIPPED` means wait one more minute
and verify once; it is not go-live evidence.

SAFE FAILURE TO SHARE: only `STOP: audit retention verify failed; diagnostics suppressed`.
