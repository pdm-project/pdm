from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pdm.formats.base import array_of_inline_tables, make_array, make_inline_table
from pdm.models.markers import get_marker
from pdm.models.requirements import parse_line

if TYPE_CHECKING:
    from pdm.project import Project


def check_fingerprint(project: Project, filename: Path) -> bool:
    return os.path.basename(filename) in ("setup.py", "setup.cfg")


def _add_marker(line: str, marker: str) -> str:
    req = parse_line(line)
    new_marker = get_marker(marker)
    req.marker = new_marker if req.marker is None else req.marker & new_marker
    return req.as_line()


def convert(project: Project, filename: Path, options: Any | None) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    from pdm.models.in_process import parse_setup_py

    parsed = parse_setup_py(str(project.environment.interpreter.executable), os.path.dirname(filename))
    metadata: dict[str, Any] = {}
    settings: dict[str, Any] = {}
    for name in [
        "name",
        "version",
        "description",
        "keywords",
        "urls",
        "readme",
    ]:
        if name in parsed:
            metadata[name] = parsed[name]
    if "authors" in parsed:
        metadata["authors"] = array_of_inline_tables(parsed["authors"])
    if "maintainers" in parsed:
        metadata["maintainers"] = array_of_inline_tables(parsed["maintainers"])
    if "classifiers" in parsed:
        metadata["classifiers"] = make_array(sorted(parsed["classifiers"]), True)
    if "python_requires" in parsed:
        metadata["requires-python"] = parsed["python_requires"]
    dependencies: list[str] = parsed.get("install_requires", [])
    optional_dependencies: dict[str, list[str]] = {}
    for key, requires in parsed.get("extras_require", {}).items():
        # Setuptools allows "<extra>:<marker>", and ":<marker>" for the default dependencies
        extra, _, marker = key.partition(":")
        if marker:
            requires = [_add_marker(req, marker) for req in requires]
        if extra.strip():
            optional_dependencies.setdefault(extra.strip(), []).extend(requires)
        else:
            dependencies.extend(requires)
    if dependencies or "install_requires" in parsed:
        metadata["dependencies"] = make_array(sorted(dependencies), True)
    if optional_dependencies or "extras_require" in parsed:
        metadata["optional-dependencies"] = {k: make_array(sorted(v), True) for k, v in optional_dependencies.items()}
    if "license" in parsed:
        metadata["license"] = make_inline_table({"text": parsed["license"]})
    if "package_dir" in parsed:
        settings["package-dir"] = parsed["package_dir"]

    entry_points = parsed.get("entry_points", {})
    if "console_scripts" in entry_points:
        metadata["scripts"] = entry_points.pop("console_scripts")
    if "gui_scripts" in entry_points:
        metadata["gui-scripts"] = entry_points.pop("gui_scripts")
    if entry_points:
        metadata["entry-points"] = entry_points
    # reset the environment as `requires-python` may change
    project.environment = None  # type: ignore[assignment]
    return metadata, settings


def export(project: Project, candidates: list, options: Any | None) -> str:
    raise NotImplementedError()
