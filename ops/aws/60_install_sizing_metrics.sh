#!/usr/bin/env bash
set -euo pipefail

repo_root=$(git -c safe.directory=/opt/hmt-crypto rev-parse --show-toplevel)
[[ "$repo_root" == /opt/hmt-crypto ]] || { echo 'FAIL: reviewed checkout unavailable'; exit 1; }
collector="$repo_root/tools/collect_ec2_sizing.py"
[[ -f "$collector" ]] || { echo 'FAIL: sizing collector unavailable'; exit 1; }

sudo install -d -o root -g root -m 0700 /var/lib/hmt-sizing
sudo tee /etc/systemd/system/hmt-sizing-sample.service >/dev/null <<'EOF'
[Unit]
Description=Collect identifier-free HMT EC2 sizing evidence
After=docker.service
Wants=docker.service

[Service]
Type=oneshot
User=root
Group=root
ExecStart=/usr/bin/python3 /opt/hmt-crypto/tools/collect_ec2_sizing.py --sample
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths=/var/lib/hmt-sizing
EOF

sudo tee /etc/systemd/system/hmt-sizing-sample.timer >/dev/null <<'EOF'
[Unit]
Description=Sample HMT EC2 sizing every five minutes while running

[Timer]
OnBootSec=5min
OnUnitActiveSec=5min
AccuracySec=30s
Persistent=true

[Install]
WantedBy=timers.target
EOF

sudo chmod 0644 \
  /etc/systemd/system/hmt-sizing-sample.service \
  /etc/systemd/system/hmt-sizing-sample.timer
sudo systemctl daemon-reload
sudo systemctl enable --now hmt-sizing-sample.timer >/dev/null
sudo systemctl start hmt-sizing-sample.service

if sudo systemctl is-active --quiet hmt-sizing-sample.timer \
  && sudo test -s /var/lib/hmt-sizing/samples.csv; then
  echo 'PASS: root-only five-minute sizing evidence collection active'
  echo 'REPORT: sudo python3 /opt/hmt-crypto/tools/collect_ec2_sizing.py --report'
else
  echo 'FAIL: sizing evidence collection did not start'
  exit 1
fi
