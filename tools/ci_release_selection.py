"""Fail-closed informational release policy and job relevance outputs."""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path

from tools.ci_release_graph import graph


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def snapshot(ref: str) -> dict[str, str]:
    paths = git("ls-tree", "-r", "--name-only", ref).splitlines()
    return {
        path: git("show", f"{ref}:{path}")
        for path in paths
        if path.endswith(".py") and path.startswith(("src/", "tests/", "tools/"))
    }


def select(base: str, full: bool) -> dict[str, str]:
    result = {
        "mode": "full",
        "backend_changed": "true",
        "ui_changed": "true",
        "pg_relevant": "true",
        "release_gate": "wait-for-full",
        "release_reason": "classification uncertain",
    }
    if full:
        result["release_reason"] = "mandatory full event; diff selection bypassed"
        return result
    try:
        if not base or set(base) == {"0"}:
            return result
        paths = git("diff", "--name-only", "--no-renames", f"{base}...HEAD").splitlines()
        if not paths:
            return result
        # Only reviewed documentation locations and UI files qualify for skipping
        # Python tests. Package data named *.md under src/ is still executable input.
        non_backend = all(
            path.startswith(("docs/", "ui/")) or ("/" not in path and path.endswith(".md"))
            for path in paths
        )
        if non_backend and "docs/release-gate.md" not in paths:
            result.update(
                mode="affected",
                backend_changed="false",
                ui_changed=str(any(p.startswith("ui/") for p in paths)).lower(),
                pg_relevant="false",
                release_gate="fast",
                release_reason="documentation or UI-only change; no Python tests required",
            )
            return result
        before, after = snapshot(base), snapshot("HEAD")
        connected_before, uncertain_before = graph(before)
        connected_after, uncertain_after = graph(after)
        connected = connected_before | connected_after
        uncertain = uncertain_before | uncertain_after
        # Current conservative owner policy admits no source exemptions.
        # Graph evidence is calculated, but ambiguous imports cannot authorize skips.
        for path in paths:
            if path in uncertain or path in connected or path.startswith("src/"):
                return result
            if path == "docs/release-gate.md":
                return result
            if not (
                path.startswith(("docs/", "ui/")) or ("/" not in path and path.endswith(".md"))
            ):
                return result
        result.update(
            mode="affected",
            ui_changed=str(any(p.startswith("ui/") for p in paths)).lower(),
            pg_relevant="false",
            release_gate="fast",
            release_reason="documentation or UI-only change",
        )
    except (OSError, ValueError, subprocess.SubprocessError, UnicodeError):
        pass
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="")
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args()
    result = select(args.base, args.full)
    for key, value in result.items():
        print(f"{key}={value}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a") as stream:
            stream.write(f"Release gate: **{result['release_gate']}**\n\n")
            stream.write(f"Reason: {result['release_reason']}\n\n")
            stream.write(
                "Non-PG source exemptions: **none**; all source paths remain conservative.\n"
            )


if __name__ == "__main__":
    main()
