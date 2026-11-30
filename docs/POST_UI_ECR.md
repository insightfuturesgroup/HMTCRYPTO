# Post-UI ARM64 images by immutable ECR digest

This is the required replacement for host-built images. It is not an AWS-resource
creation procedure and does not authorize deployment or gate opening.

The manual `build-arm64-ecr` workflow accepts only a full commit already reachable
from `main`, runs in the protected `production-images` GitHub environment, obtains
short-lived AWS access through OIDC, builds `linux/arm64` API/worker/UI targets, and
uploads an immutable digest manifest. No repository or long-lived AWS secret is used.

Provision the reviewed low-cost AWS resources with
[`COST_OPTIMIZED_AWS.md`](COST_OPTIMIZED_AWS.md). The resulting resources are:

- three private, encrypted ECR repositories with immutable tags and scan-on-push;
- a GitHub OIDC role whose trust `sub` is exactly
  `repo:insightfuturesgroup/HMTCRYPTO:environment:production-images`;
- build-role permissions limited to ECR authorization plus layer/image writes for
  those three repositories;
- instance-role permissions limited to ECR authorization and layer/image reads for
  those repositories;
- protected environment variables `AWS_REGION`, `AWS_ROLE_TO_ASSUME`,
  `ECR_API_REPOSITORY`, `ECR_WORKER_REPOSITORY`, and `ECR_UI_REPOSITORY`.

ECR is regional AWS-managed storage, not a registry process on the EC2 instance. It
remains available while EC2 is stopped. The repositories use standard AES-256
encryption, basic scan-on-push and lifecycle cleanup rather than a paid VPC endpoint,
customer-managed KMS key or self-hosted registry.

The digest artifact must be SHA-256 verified before its values are installed under
root-only `/etc/hmt`. Deployment uses both compose files and never builds:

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
