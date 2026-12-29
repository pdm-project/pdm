from __future__ import annotations

import functools
import operator
import os
from typing import TYPE_CHECKING, Any

from packaging.markers import default_environment

from pdm.compat import tomllib
from pdm.formats.base import make_array
from pdm.models.markers import Marker, get_marker
from pdm.models.requirements import FileRequirement, Requirement
from pdm.utils import cd

if TYPE_CHECKING:
    from argparse import Namespace
    from os import PathLike

    from pdm._types import RequirementDict
    from pdm.models.backends import BuildBackend
    from pdm.project import Project

MARKER_KEYS = list(default_environment().keys())
#: Top-level Pipfile tables that are not package categories, as defined by pipenv.
NON_CATEGORY_SECTIONS = {"build-system", "pipenv", "requires", "scripts", "source", "packages", "dev-packages"}


def _convert_specifier(version: str) -> str:
    """Pipenv reads a version without an operator, like ``"2.31.0"``, as an exact pin."""
    if version.strip() in ("", "*") or version.lstrip().startswith(("<", ">", "=", "!", "~")):
        return version
    return f"=={version}"


def convert_pipfile_requirement(
    name: str, req: RequirementDict, backend: BuildBackend, allow_editable: bool = False
) -> str:
    """Convert a Pipfile requirement to a requirement line.

    ``editable = true`` is kept only when ``allow_editable`` is set, because
    editable requirements are only allowed in dependency groups. In the main
    dependencies the package becomes a plain path (or VCS) requirement, as
    with Poetry's ``develop = true``.
    """
    if isinstance(req, str):
        req = _convert_specifier(req)
    elif isinstance(req, dict):
        if not allow_editable:
            req.pop("editable", None)
        if "version" in req:
            req["version"] = _convert_specifier(str(req["version"]))
        if "file" in req:
            # Pipenv stores remote archives as `{file = "<url>"}`.
            req["url"] = req.pop("file")
        markers: list[Marker] = []
        if "markers" in req:
            markers.append(get_marker(req["markers"]))  # type: ignore[arg-type]
        for key in MARKER_KEYS:
            if key in req:
                # A space keeps alphabetic operators such as `in` apart from the key
                marker = get_marker(f"{key} {req[key]}")
                markers.append(marker)
                del req[key]

        if markers:
            marker = functools.reduce(operator.and_, markers)
            req["marker"] = str(marker).replace('"', "'")
    r = Requirement.from_req_dict(name, req)
    if isinstance(r, FileRequirement):
        r.relocate(backend)
    return r.as_line()


def check_fingerprint(project: Project, filename: PathLike) -> bool:
    return os.path.basename(filename) == "Pipfile"


def convert(project: Project, filename: PathLike, options: Namespace | None) -> tuple[dict[str, Any], dict[str, Any]]:
    # Relative paths in a Pipfile are relative to the Pipfile itself, not the current directory.
    with open(filename, "rb") as fp, cd(os.path.dirname(os.path.abspath(filename))):
        data = tomllib.load(fp)
        result = {}
        settings: dict[str, Any] = {}
        backend = project.backend
        if "pipenv" in data and "allow_prereleases" in data["pipenv"]:
            settings.setdefault("resolution", {})["allow-prereleases"] = data["pipenv"]["allow_prereleases"]
        if "requires" in data:
            # `[requires]` may carry only other markers, e.g. `platform_system`. Writing
            # the missing version out anyway produced `requires-python = ">=None"`, which
            # is not a valid specifier and breaks the generated pyproject.toml.
            python_version = data["requires"].get("python_full_version") or data["requires"].get("python_version")
            if python_version:
                result["requires-python"] = f">={python_version}"
        if "source" in data:
            settings["source"] = data["source"]
        result["dependencies"] = make_array(  # type: ignore[assignment]
            [convert_pipfile_requirement(k, req, backend) for k, req in data.get("packages", {}).items()],
            True,
        )
        settings["dev-dependencies"] = {
            "dev": make_array(
                [
                    convert_pipfile_requirement(k, req, backend, allow_editable=True)
                    for k, req in data.get("dev-packages", {}).items()
                ],
                True,
            )
        }
        # Any other table is a custom package category, which maps to a dependency group.
        for category, packages in data.items():
            if category in NON_CATEGORY_SECTIONS or not isinstance(packages, dict):
                continue
            settings["dev-dependencies"][category] = make_array(
                [convert_pipfile_requirement(k, req, backend, allow_editable=True) for k, req in packages.items()],
                True,
            )
        return result, settings


def export(project: Project, candidates: list, options: Any) -> None:
    raise NotImplementedError()
