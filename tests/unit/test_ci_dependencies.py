"""Dependency layer preserves requirement strings without reinterpretation."""

from tools.ci_dependencies import requirements


def test_requirement_extras_markers_and_build_requirements_are_preserved():
    project = {
        "build-system": {"requires": ["hatchling>=1.26,<2"]},
        "project": {
            "dependencies": ['package[extra]>=1; python_version >= "3.13"'],
            "optional-dependencies": {"dev": ["pytest-testmon==2.4.1"]},
        },
    }
    assert requirements(project) == [
        "hatchling>=1.26,<2",
        'package[extra]>=1; python_version >= "3.13"',
        "pytest-testmon==2.4.1",
    ]
