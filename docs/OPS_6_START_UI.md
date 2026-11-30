# Ops-6: locked first UI start

RUN ON: EC2 interactive Session Manager shell.

FOLDER: `cd /opt/hmt-crypto`

PROMPTS: reviewed full SHA and hidden Elastic IP from the EC2 console. No credential
is a command argument. Ops-4b and ops-5 must already have passed.

COMMAND: `bash ops/aws/40_start_ui.sh`

EXPECTED OUTPUT: PASS for closed-gate release preflight, protected `/etc/hmt` env, DNS, TCP 80/443
readiness, memory, disk and images; then ordered starts for redis, API/worker/private
worker, UI and Caddy with `--no-deps --no-build`; API liveness status 200.
The API check waits for the container healthcheck and then verifies HTTP 200 from
inside the unexposed API container; it does not assume host port 8000 is published.
The persistent CA remains root-owned mode 0600 under `/etc/hmt`. Before container
start, ops-6 copies that public certificate to root-owned mode 0444 under
`/etc/hmt/container-ca`; only this public copy is mounted read-only. The stop
command retains it so existing containers can restart after a server reboot.
The original certificate and all credential files remain root-only mode 0600.

FAILURE FORMAT: share only STOP/PASS lines, service name and HTTP status. Inspect
logs locally for secrets before sharing any excerpt. No migrate service is run.

STOP COMMAND: `bash ops/aws/40_start_ui.sh --stop`. It preserves images, protected
configuration and Docker volumes. It does not alter AWS resources or gates.
