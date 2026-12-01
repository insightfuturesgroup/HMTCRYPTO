"""Narrow release recovery: reuse green PR evidence only for an identical application."""

from __future__ import annotations

import argparse
import json
import os
import subprocess

BASELINE = "0fafadd5f026560b6ccde7867db09f6808d720f2"
BASELINE_RUN = 46552448874
ALLOWED = frozenset(
    {
        ".github/workflows/verify.yml",
        ".github/workflows/build-arm64-ecr.yml",
        "tools/release_recovery.py",
        "tests/unit/test_release_recovery.py",
        "tests/integration/test_kill_workflow_worker.py",
        "docs/RELEASE_RECOVERY.md",
    }
)
REQUIRED_JOBS = frozenset(
    {"event-policy", "backend", "affected-tests", "postgres-acceptance", "ui", "deployment-shape"}
)


def output(*args: str) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def eligible(paths: list[str]) -> bool:
    return bool(paths) and set(paths) <= ALLOWED


def verify_baseline(run: dict, jobs: list[dict]) -> None:
    if (
        run.get("id") != BASELINE_RUN
        or run.get("head_sha") != BASELINE
        or run.get("event") != "pull_request"
        or run.get("path") != ".github/workflows/verify.yml"
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
    ):
        raise ValueError("baseline run not exact and green")
    for name in REQUIRED_JOBS:
        matches = [job for job in jobs if job.get("name") == name]
        if len(matches) != 1 or matches[0].get("conclusion") != "success":
            raise ValueError("baseline job missing, duplicate or not successful")


def verify_recovery(run: dict, jobs: list[dict], sha: str) -> None:
    if (
        run.get("head_sha") != sha
        or run.get("event") != "workflow_dispatch"
        or run.get("path") != ".github/workflows/verify.yml"
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
    ):
        raise ValueError("recovery run not exact and green")
    for name in ("event-policy", "targeted-recovery", "deployment-shape"):
        matches = [job for job in jobs if job.get("name") == name]
        if len(matches) != 1 or matches[0].get("conclusion") != "success":
            raise ValueError("recovery job missing, duplicate or not successful")


def evidence(run_id: int) -> tuple[dict, list[dict]]:
    repo = os.environ["GITHUB_REPOSITORY"]
    run = json.loads(output("gh", "api", f"repos/{repo}/actions/runs/{run_id}"))
    jobs = json.loads(output("gh", "api", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"))
    if jobs["total_count"] != len(jobs["jobs"]):
        raise ValueError("incomplete job evidence")
    return run, jobs["jobs"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-evidence", action="store_true")
    parser.add_argument("--recovery-run", type=int)
    args = parser.parse_args()
    try:
        # Two-tree comparison, including renames/deletions; never latest-commit-only.
        paths = output("git", "diff", "--no-renames", "--name-only", BASELINE, "HEAD").splitlines()
        if not eligible(paths):
            raise ValueError("application or unreviewed files changed")
        if args.verify_evidence or args.recovery_run:
            verify_baseline(*evidence(BASELINE_RUN))
            if args.recovery_run:
                verify_recovery(
                    *evidence(args.recovery_run), output("git", "rev-parse", "HEAD").strip()
                )
            print("PASS: exact green PR evidence and unchanged application/migrations")
        else:
            print("recovery=true")
        return 0
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        if args.verify_evidence or args.recovery_run:
            print("FAIL: recovery evidence unavailable or outside reviewed scope")
            return 1
        print("recovery=false")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
