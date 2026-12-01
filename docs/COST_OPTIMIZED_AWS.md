# Cost-optimized ECR and pre-live EC2 schedule

This keeps the existing Elastic IP and `t4g.medium`, stores immutable release images
off-host in private ECR, and defaults EC2 to 09:00–20:00 Asia/Kolkata daily. An
administrator can change or disable that daily schedule under General Settings.
The schedules are pre-live only and must be disabled before any trading gate opens.

The reviewed stack creates or manages only:

- three private AES-256 ECR repositories with immutable tags, basic scan-on-push and
  lifecycle retention of three tagged releases;
- one GitHub OIDC publisher role scoped to those repositories;
- one separate GitHub OIDC deploy role scoped to the existing instance and custom
  immutable-release SSM document;
- one custom SSM command document accepting only a reviewed SHA and digest image URIs;
- one pull-only policy on the instance's existing role;
- two EventBridge Scheduler schedules scoped to the existing instance;
- one encrypted scheduler failure queue, email topic and failure alarm.

It does not create another EC2 instance, change the Elastic IP, resize EC2, open a
security group, run a migration, or change a trading/dispatch gate. After this stack is
applied, a green `verify` push run on `main` automatically builds and deploys that exact
SHA. If EC2 is stopped it is started and intentionally left running.

Both OIDC roles bind to GitHub's immutable subject format: the canonical owner and
repository names plus their numeric GitHub IDs and the exact environment name. The
operator obtains those public IDs through the GitHub API, validates them, and never
prints them. This is required for repositories created after 15 July 2026 and prevents
namespace reuse from inheriting cloud trust.

## Temporary AWS access

Prefer an IAM Identity Center/SSO session already active in the Mac terminal. If that is
not available, obtain short-lived three-part STS credentials from the authorized AWS
console. Never use or create a long-lived IAM-user key for this procedure. The operator
tool collects the access-key ID, secret access key and session token through hidden
prompts and retains them only in process memory; it does not use argv, environment
variables, shell history, logs or disk.

AWS CLI v2 browser-login profiles are also supported. Set `AWS_PROFILE` on the command;
the tool captures `aws configure export-credentials` and passes the temporary values to
boto3 in memory, working around SDKs that do not directly support `login_session`.

## Dry-run

RUN ON: Mac VS Code terminal.

FOLDER: `cd ~/HMT_Hitashi/HMTCRYPTO-fixes`

PROMPTS:

- EC2 instance ID: EC2 console → Instances → the existing Mumbai instance.
- Scheduler alert email: the operator address that will confirm the SNS subscription.
- With `--temporary-credentials`, the three short-lived values from the authorized AWS
  console's command-line access page.

COMMAND when the standard AWS profile/session is active:

```bash
HMT_PYTHON_BIN=~/hmt-venv-3.13.10/bin/python \
  bash ops/mac/04_configure_cost_optimized_aws.sh --dry-run
```

COMMAND for hidden in-memory temporary credentials:

```bash
HMT_PYTHON_BIN=~/hmt-venv-3.13.10/bin/python \
  bash ops/mac/04_configure_cost_optimized_aws.sh \
  --dry-run --temporary-credentials
```

EXPECTED OUTPUT:

```text
PASS: reviewed t4g.small/medium arm64 instance and single instance role verified
PASS: reviewed ECR, OIDC and daily scheduler template contract
DRY RUN: read only; would create or reconcile the reviewed AWS stack
```

SAFE FAILURE TO SHARE: only
`STOP: cost-optimized AWS configuration failed; identifiers suppressed`.

## Apply and verify

RUN ON and FOLDER: same Mac terminal and repository. Use the same credential mode and
hidden values as dry-run.

APPLY COMMAND:

```bash
HMT_PYTHON_BIN=~/hmt-venv-3.13.10/bin/python \
  bash ops/mac/04_configure_cost_optimized_aws.sh \
  --apply --temporary-credentials
```

Type `APPLY` only after reviewing the fixed resource list above. CloudFormation may take
several minutes. The tool creates the GitHub `production-images` and
`production-deploy` environments. It sets non-secret variables and stores the instance
identifier as a masked deploy-environment secret through standard input. Confirm the
AWS SNS subscription email.

VERIFY COMMAND:

```bash
HMT_PYTHON_BIN=~/hmt-venv-3.13.10/bin/python \
  bash ops/mac/04_configure_cost_optimized_aws.sh \
  --verify --temporary-credentials
```

EXPECTED: stack, ECR policy, deploy role/document, daily schedule and GitHub-variable
PASS lines. The tool
never prints account IDs, ARNs, instance IDs, repository URLs or credential values.

## Seven-day sizing evidence

Do not resize yet. After the reviewed checkout containing the collector is deployed:

RUN ON: EC2 interactive Session Manager shell.

FOLDER: `/opt/hmt-crypto`

COMMAND:

```bash
cd /opt/hmt-crypto
bash ops/aws/60_install_sizing_metrics.sh
```

EXPECTED: `PASS: root-only five-minute sizing evidence collection active`. Samples stay
under root-only `/var/lib/hmt-sizing` on encrypted EBS and are not sent to AWS.

After seven running weekdays:

```bash
sudo python3 /opt/hmt-crypto/tools/collect_ec2_sizing.py --report
```

Only a PASS for every threshold permits planning a separate stopped-state `t4g.small`
trial. Any FAIL retains `t4g.medium`.

For the owner-approved immediate trial, run this once while all six services are
healthy:

```bash
sudo python3 /opt/hmt-crypto/tools/collect_ec2_sizing.py --immediate-report
```

This stricter snapshot requires at most 1024 MiB host memory, CPU below 40%, no
swap, restart or OOM evidence, disk at or below 70%, and every required container.
A PASS permits only a gates-closed, reversible trial; a FAIL retains `t4g.medium`.

## General Settings server control

The administrator-facing General Settings page reads the two exact AWS schedules.
It can set a daily start and stop time in `Asia/Kolkata`, enable or disable both,
or request an immediate stop. Immediate stop is rejected unless every trading and
dispatch gate is closed, the latest reconciliation has no positions or open orders,
and no pending or uncertain execution exists. Once EC2 is stopped, the portal cannot
start itself; use the next daily start or the AWS console.

## Mumbai locality and read-only latency

Supabase identifies South Asia (Mumbai) as `ap-south-1`. Verify the running deployment
from the EC2 Session Manager shell; the check displays no connection URL, project
reference, credentials, account ID or instance ID:

```bash
cd /opt/hmt-crypto
bash ops/aws/70_verify_mumbai_runtime.sh
```

The probe requires EC2 IMDS to report `ap-south-1`, validates that the active runtime
connection uses an `ap-south-1.pooler.supabase.com` host, performs five read-only
`SELECT 1` round trips with the installed CA, and measures local API, public HTTPS API
and Delta India public-GET latency. Every measured p95 must be below one second.

This proves locality and current read-only network behavior only. It does not prove
webhook-to-order latency, exchange matching latency or fill latency, and it never sends a
webhook or places an order. Those require the separately approved controlled-activation
exercise after all go-live blockers are closed.

## Before staged activation

Automatic stopping is prohibited once continuous private feeds, reconciliation or
protected exits are required. Disable both schedules before any trading gate opens:

```bash
HMT_PYTHON_BIN=~/hmt-venv-3.13.10/bin/python \
  bash ops/mac/04_configure_cost_optimized_aws.sh \
  --disable-schedules --temporary-credentials
```

Type `DISABLE`, then verify both schedules are disabled in AWS. Disabling schedules does
not open a gate. Re-enabling them later requires the explicit `--enable-schedules` mode
and `ENABLE` confirmation.
