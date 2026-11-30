# Post-UI ARM64 images by immutable ECR digest

This is the required replacement for host-built images. It is not an AWS-resource
creation procedure and does not authorize deployment or gate opening.

After the `verify` workflow for a push to `main` completes successfully, the
`build-arm64-ecr` workflow admits that exact green SHA, obtains short-lived AWS access
through OIDC, builds `linux/arm64` API/worker/UI targets, and deploys the immutable
digests. A manual dispatch remains available for a previously green main SHA. Pull
requests never deploy. No repository or long-lived AWS secret is used.

Provision the reviewed low-cost AWS resources with
[`COST_OPTIMIZED_AWS.md`](COST_OPTIMIZED_AWS.md). The resulting resources are:

- three private, encrypted ECR repositories with immutable tags and scan-on-push;
- a GitHub OIDC role whose trust `sub` is exactly
  `repo:insightfuturesgroup/HMTCRYPTO:environment:production-images`;
- build-role permissions limited to ECR authorization plus layer/image writes for
  those three repositories;
- instance-role permissions limited to ECR authorization and layer/image reads for
  those repositories;
- a second GitHub OIDC role trusted only by the `production-deploy` environment;
- a custom SSM document whose only inputs are one full SHA and three digest-pinned
  Mumbai ECR image references;
- protected environment variables `AWS_REGION`, `AWS_ROLE_TO_ASSUME`,
  `ECR_API_REPOSITORY`, `ECR_WORKER_REPOSITORY`, and `ECR_UI_REPOSITORY`.
- deploy-environment variables for the deploy role/document and a masked instance-ID
  environment secret. The instance ID is an identifier, not an application credential.

ECR is regional AWS-managed storage, not a registry process on the EC2 instance. It
remains available while EC2 is stopped. The repositories use standard AES-256
encryption, basic scan-on-push and lifecycle cleanup rather than a paid VPC endpoint,
customer-managed KMS key or self-hosted registry.

The bounded server script pulls by digest using the instance role, refuses to proceed
unless the live database revision equals the image's Alembic head, and never runs a
migration. It atomically installs the manifest as root-only
`/etc/hmt/arm64-images.env`. Deployment uses both compose files and never builds:

```bash
sudo docker compose \
  -f docker-compose.ec2.yml \
  -f deploy/ec2/docker-compose.ecr.yml \
  --env-file /etc/hmt/arm64-images.env \
  pull api worker private-worker ui

sudo docker compose \
  -f docker-compose.ec2.yml \
  -f deploy/ec2/docker-compose.ecr.yml \
  --env-file /etc/hmt/arm64-images.env \
  up -d --no-build --no-deps api worker private-worker ui
```

The instance uses its role for the temporary ECR login. Do not place an AWS key in
the repository, environment file, SSM command text, shell history, or server disk.
Verify the running containers' `RepoDigests`, release SHA, health, closed gates, and
rollback digest before accepting this checklist item.

If the instance is stopped, automation starts it and leaves it running. It waits for
SSM, runs only the custom document, and suppresses command output in GitHub. A failed
health check restores the previous checkout and digest manifest. On the first ECR
deployment, rollback uses the retained host-built images. Automatic deployment never
opens a gate, changes a secret, applies a migration, or stops the instance afterward.
