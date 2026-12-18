from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qsl, urlencode, urlsplit

import tomlkit
from dep_logic.markers import BaseMarker

from pdm.models.candidates import Candidate
from pdm.models.markers import Marker, evaluate_marker_groups, get_marker
from pdm.models.repositories import LockedRepository, Package
from pdm.models.requirements import (
    FileRequirement,
    NamedRequirement,
    Requirement,
    VcsRequirement,
    filter_requirements_with_extras,
    strip_extras,
)
from pdm.project.core import Project
from pdm.utils import get_requirement_from_override, normalize_name

#: uv requires ``project.name`` and ``project.version`` to be present, while PDM allows a
#: project without them (an "application"). In that case a placeholder is written to the
#: generated ``pyproject.toml`` and the resulting root entry is filtered out again when the
#: uv lockfile is read back.
PLACEHOLDER_NAME = "pdm-placeholder-project"
PLACEHOLDER_VERSION = "0.0.0"


@dataclass
class _UvFileBuilder:
    project: Project
    requires_python: str
    requirements: list[Requirement]
    locked_repository: LockedRepository
    stack: ExitStack = field(default_factory=ExitStack, init=False)

    @cached_property
    def default_source(self) -> str:
        return cast(str, self.project.sources[0].url)

    @cached_property
    def workspace_members(self) -> list[str]:
        workspace = self.project.pyproject.settings.get("workspace") or {}
        return [str(member) for member in workspace.get("members", [])]

    @cached_property
    def workspace_dependency_names(self) -> set[str]:
        return {req.identify() for req in self.project.iter_workspace_dependencies()}

    def __post_init__(self) -> None:
        self._enter_path(self.project.root / "uv.lock")

    def build_pyproject_toml(self) -> Path:
        data = self.project.pyproject.open_for_read()

        uv_overrides = []
        for override_key, override_value in (
            data.get("tool", {}).get("pdm", {}).get("resolution", {}).get("overrides", {}).items()
        ):
            uv_overrides.append(f"{get_requirement_from_override(override_key, override_value)}")

        if uv_overrides:
            data.setdefault("tool", {}).setdefault("uv", {}).setdefault("override-dependencies", []).extend(
                uv_overrides
            )

        data.setdefault("project", {})["requires-python"] = self.requires_python
        if not data["project"].get("name"):
            data["project"]["name"] = PLACEHOLDER_NAME
        if not data["project"].get("version") and "version" not in data["project"].get("dynamic", []):
            data["project"]["version"] = PLACEHOLDER_VERSION
        data.pop("dependency-groups", None)
        data.setdefault("project", {}).pop("optional-dependencies", None)
        if self.workspace_members:
            uv_workspace = data.setdefault("tool", {}).setdefault("uv", {}).setdefault("workspace", {})
            uv_workspace["members"] = self.workspace_members
        sources = {}
        collected_deps: dict[str, list[str]] = {}
        for dep in self.requirements:
            if workspace_name := self._get_workspace_name(dep):
                entry = dep.as_line() if dep.is_named else workspace_name
                sources[workspace_name] = {"workspace": True}
            elif isinstance(dep, FileRequirement):
                entry = self._get_name(dep)
                sources[entry] = self._build_source(dep)
            else:
                entry = dep.as_line()
            if isinstance(dep, FileRequirement):
                entry = NamedRequirement.create(name=entry, extras=dep.extras, marker=dep.marker).as_line()
            for group in dep.groups:
                collected = collected_deps.setdefault(group, [])
                if entry not in collected:
                    collected.append(entry)

        for group, deps in collected_deps.items():
            if group == "default":
                data.setdefault("project", {})["dependencies"] = deps
            else:
                data.setdefault("project", {}).setdefault("optional-dependencies", {})[group] = deps

        if sources:
            data.setdefault("tool", {}).setdefault("uv", {}).setdefault("sources", {}).update(sources)

        path = self._enter_path(self.project.root / "pyproject.toml")
        with path.open("w", newline="", encoding="utf-8") as f:
            tomlkit.dump(data, f)
        return path

    def _enter_path(self, path: Path) -> Path:
        if not path.exists():
            self.stack.callback(path.unlink, True)
            return path
        try:
            name = tempfile.mktemp(dir=path.parent, prefix=f"{path.name}.")
            backup = path.rename(name)
        except OSError:
            # The file cannot be renamed, for example when it is a bind mount
            # in a container (EBUSY) or the directory is read-only. Keep the
            # content in memory and restore it in place instead.
            content = path.read_bytes()

            @self.stack.callback
            def restore_in_place() -> None:
                path.write_bytes(content)
        else:

            @self.stack.callback
            def restore() -> None:
                path.unlink(True)
                backup.rename(path)

        return path

    def build_uv_lock(self, include_self: bool = False) -> Path:
        locked_repo = self.locked_repository
        packages: list[dict[str, Any]] = []
        for key in locked_repo.packages:
            if "[" in key[0]:  # skip entries with extras
                continue
            # Merge related entries with the same name and version
            related_packages = [
                p for k, p in locked_repo.packages.items() if strip_extras(k[0])[0] == key[0] and k[1:] == key[1:]
            ]
            packages.append(self._build_lock_entry(related_packages))
        name = self.project.name or PLACEHOLDER_NAME
        version = self.project.pyproject.metadata.get("version") or PLACEHOLDER_VERSION
        this_package = {
            "name": normalize_name(name),
            "version": version,
            "source": {"editable" if include_self else "virtual": "."},
        }
        dependencies: list[dict[str, Any]] = []
        optional_dependencies: dict[str, list[dict[str, Any]]] = {}
        for req in self.requirements:
            for group in req.groups:
                if (dep := self._make_dependency(None, req, group=group)) is None:
                    continue
                if group == "default":
                    target_group = dependencies
                else:
                    target_group = optional_dependencies.setdefault(group, [])
                if dep not in target_group:
                    target_group.append(dep)
        if dependencies:
            this_package["dependencies"] = dependencies  # type: ignore[assignment]
        if optional_dependencies:
            this_package["optional-dependencies"] = optional_dependencies
        packages.append(this_package)

        data = {"version": 1, "requires-python": self.requires_python}
        if packages:
            data["package"] = packages
        path = self.project.root / "uv.lock"
        with path.open("w", newline="", encoding="utf-8") as f:
            tomlkit.dump(data, f)
        return path

    def _get_name(self, req: FileRequirement) -> str:
        if req.key:
            return req.key
        can = Candidate(req).prepare(self.project.environment)
        return normalize_name(can.metadata.name)

    def _get_workspace_name(self, req: Requirement) -> str | None:
        name = strip_extras(req.identify())[0]
        if name in self.workspace_dependency_names:
            return name
        return None

    def _build_source(self, req: FileRequirement) -> dict[str, Any]:
        result: dict[str, Any]
        if isinstance(req, VcsRequirement):
            result = {req.vcs: req.repo}
            if req.ref:
                result["rev"] = req.ref
            if req.subdirectory:
                result["subdirectory"] = req.subdirectory
        elif req.path:
            result = {"path": req.str_path}
        else:
            result = {"url": req.url}
        if req.editable:
            result["editable"] = True
        return result

    def _build_lock_source(self, req: Requirement) -> dict[str, Any]:
        if isinstance(req, VcsRequirement):
            source = urlsplit(req.repo)
            query = dict(parse_qsl(source.query))
            if req.ref:
                query["rev"] = req.ref
            if req.subdirectory:
                query["subdirectory"] = req.subdirectory
            return {req.vcs: source._replace(query=urlencode(query), fragment=req.revision or "").geturl()}
        elif isinstance(req, FileRequirement):
            if req.editable:
                return {"editable": req.str_path}
            elif req.path:
                return {"path": req.str_path}
            else:
                return {"url": req.url}
        else:
            return {"registry": self.default_source}

    def _build_lock_entry(self, packages: list[Package]) -> dict[str, Any]:
        packages.sort(key=lambda x: len(x.candidate.req.extras or []))
        candidate = packages[0].candidate
        req = candidate.req
        result: dict[str, Any] = {
            "name": candidate.name,
            "version": candidate.version,
            "source": self._build_lock_source(req),
        }
        is_local = isinstance(req, FileRequirement) and req.path
        for file_hash in candidate.hashes:
            filename = file_hash.get("url", file_hash.get("file", ""))
            is_wheel = filename.endswith(".whl")
            if is_local:
                item = {"filename": file_hash.get("file", filename), "hash": file_hash["hash"]}
            else:
                item = {"url": file_hash.get("url", filename), "hash": file_hash["hash"]}
            if is_wheel:
                result.setdefault("wheels", []).append(item)
            else:
                result["sdist"] = item
        optional_dependencies: dict[str, list[dict[str, Any]]] = {}
        for package in packages:
            if package.dependencies is None:
                continue
            if not package.candidate.req.extras:
                deps = [
                    self._make_dependency(package, dep)
                    for dep in filter_requirements_with_extras(package.dependencies, ())
                ]
                result["dependencies"] = [dep for dep in deps if dep is not None]
            else:
                for extra in package.candidate.req.extras:
                    if extra not in optional_dependencies:
                        deps = [
                            self._make_dependency(package, dep)
                            for dep in filter_requirements_with_extras(
                                package.dependencies, (extra,), include_default=True
                            )
                            if dep.key != candidate.req.key or dep.extras
                        ]
                        optional_dependencies[extra] = [dep for dep in deps if dep is not None]

        if optional_dependencies:
            result["optional-dependencies"] = optional_dependencies
        return result

    def _entry_marker(self, package: Package, group: str | None = None) -> Marker:
        marker = package.candidate.req.marker or get_marker("")
        if isinstance(package.marker, BaseMarker) and not package.marker.is_any():
            if group is not None:
                extras, dependency_groups = self.project.split_extras_groups([group])
                pkg_marker = evaluate_marker_groups(package.marker, extras, dependency_groups)
            else:
                pkg_marker = package.marker
            marker &= Marker(pkg_marker)
        return marker

    def _make_dependency(
        self, parent: Package | None, req: Requirement, group: str | None = None
    ) -> dict[str, Any] | None:
        locked_repo = self.locked_repository
        parent_marker = req.marker or get_marker("")
        if parent is not None:
            parent_marker &= self._entry_marker(parent)
        matching_entries = [e for k, e in locked_repo.packages.items() if k[0] == req.key]

        def marker_match(entry: Package) -> bool:
            return not (parent_marker & self._entry_marker(entry, group)).is_empty()

        if not matching_entries:
            return None
        result: dict[str, Any] = {}
        if len(matching_entries) == 1:
            candidate = matching_entries[0].candidate
            multiple = False
        else:
            matched = next((e.candidate for e in matching_entries if marker_match(e)), None)
            if matched is None:
                return None
            candidate = matched
            multiple = True
        result.update({"name": candidate.name})
        if multiple:
            result.update(version=candidate.version, source=self._build_lock_source(candidate.req))
        if req.extras:
            result["extra"] = list(req.extras)
        if req.marker is not None:
            result["marker"] = str(req.marker)
        return result


@contextmanager
def uv_file_builder(
    project: Project, requires_python: str, requirements: list[Requirement], locked_repository: LockedRepository
) -> Iterator[_UvFileBuilder]:
    builder = _UvFileBuilder(project, requires_python, requirements, locked_repository)
    with builder.stack:
        yield builder
