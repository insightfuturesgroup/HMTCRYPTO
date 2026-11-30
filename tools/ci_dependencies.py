"""Emit unmodified PEP 508 requirements for the test dependency layer."""

import tomllib
from pathlib import Path


def requirements(project: dict) -> list[str]:
    return [
        *project["build-system"]["requires"],
        *project["project"]["dependencies"],
        *project["project"]["optional-dependencies"]["dev"],
    ]


if __name__ == "__main__":
    print("\n".join(requirements(tomllib.loads(Path("pyproject.toml").read_text()))))
