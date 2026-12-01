"""Exact-tree realtime display release; separate from the previous market exception."""

from __future__ import annotations

import argparse
import subprocess

from tools.market_release import verify_market_run
from tools.release_recovery import (
    BASELINE_RUN,
    evidence,
    output,
    verify_baseline,
)

APPROVED = "ec458c341408d5d9537c99460c3d0189799f61b5"
DEPLOYED = "f3261122858d9656aa8c386d98dd3cc39e5d4197"
DEPLOYED_RUN = 46614905772
RELEASE_FILES = frozenset(
    {
        ".github/workflows/verify.yml",
        ".github/workflows/build-arm64-ecr.yml",
        "tools/realtime_release.py",
        "tests/unit/test_realtime_release.py",
        "docs/REALTIME_RELEASE.md",
    }
)


def verify_tree(paths: list[str]) -> None:
    if not set(paths) <= RELEASE_FILES:
        raise ValueError("tree differs from reviewed realtime application")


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
        verify_market_run(*evidence(DEPLOYED_RUN), DEPLOYED)
        if args.release_run:
            verify_market_run(
                *evidence(args.release_run), output("git", "rev-parse", "HEAD").strip()
            )
        print("PASS: reviewed realtime application tree and exact release evidence")
        return 0
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        print("FAIL: scoped realtime release evidence invalid; no deployment authorized")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
