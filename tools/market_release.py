"""Owner-approved exact-tree market/UI release; not a reusable source-change bypass."""

from __future__ import annotations

import argparse
import subprocess

from tools.release_recovery import (
    BASELINE_RUN,
    evidence,
    output,
    verify_baseline,
    verify_recovery,
)

APPROVED = "67e4af15d6e1feebfa60b6d737c866ce3afcb70d"
DEPLOYED = "4460e37f4c2d1b52c241edea931ffbe5778b25c9"
DEPLOYED_RUN = 46586425303
RELEASE_FILES = frozenset(
    {
        ".github/workflows/verify.yml",
        ".github/workflows/build-arm64-ecr.yml",
        "tools/market_release.py",
        "tests/unit/test_market_release.py",
        "docs/MARKET_RELEASE.md",
    }
)


def verify_tree(paths: list[str]) -> None:
    if not set(paths) <= RELEASE_FILES:
        raise ValueError("tree differs from owner-approved application")


def verify_market_run(run: dict, jobs: list[dict], sha: str) -> None:
    verify_recovery(run, jobs, sha)
    matches = [job for job in jobs if job.get("name") == "targeted-market-ui"]
    if len(matches) != 1 or matches[0].get("conclusion") != "success":
        raise ValueError("exact-SHA UI evidence missing or not green")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--release-run", type=int)
    args = parser.parse_args()
    try:
        # Anchor to an immutable approved commit and require its history, too.
        output("git", "merge-base", "--is-ancestor", APPROVED, "HEAD")
        verify_tree(
            output("git", "diff", "--no-renames", "--name-only", APPROVED, "HEAD").splitlines()
        )
        verify_baseline(*evidence(BASELINE_RUN))
        verify_recovery(*evidence(DEPLOYED_RUN), DEPLOYED)
        if args.release_run:
            verify_market_run(
                *evidence(args.release_run), output("git", "rev-parse", "HEAD").strip()
            )
        print("PASS: owner-approved application tree and exact release evidence")
        return 0
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        print("FAIL: scoped market release evidence invalid; no deployment authorized")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
