from __future__ import annotations

import dataclasses
import itertools
import posixpath
from collections.abc import Collection
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, cast

from dep_logic.markers import AnyMarker, BaseMarker, MarkerUnion, parse_marker

from pdm.cli.utils import normalize_name
from pdm.exceptions import CandidateNotFound, PdmException
from pdm.models.candidates import Candidate
from pdm.models.markers import EnvSpec, Marker, evaluate_marker_groups, exclude_multi, get_marker
from pdm.models.repositories.base import BaseRepository, CandidateMetadata
from pdm.models.requirements import FileRequirement, Requirement, parse_line
from pdm.utils import cd, url_to_path, url_without_fragments

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from typing import Any

    from pdm._types import FileHash, RepositoryConfig
    from pdm.environments import BaseEnvironment
    from pdm.project import Project

    CandidateKey = tuple[str, str | None, str | None, bool]


@dataclasses.dataclass(frozen=True)
class Package:
    candidate: Candidate
    dependencies: list[str] | None = None
    summary: str = ""
    marker: BaseMarker = dataclasses.field(default_factory=AnyMarker)


def _platform_markers(env_spec: EnvSpec, others: list[EnvSpec]) -> tuple[Marker, Marker] | None:
    """Build a ``(only, without)`` marker pair for the platform of ``env_spec``.

    ``only`` matches that platform alone while ``without`` matches all the others.
    ``platform_machine`` is added only when another target shares the same
    ``sys_platform``, to keep the markers short. Return ``None`` for a target that
    isn't restricted to a platform.
    """
    platform = env_spec.platform
    if platform is None:
        return None
    pairs = [("sys_platform", platform.sys_platform)]
    if any(other.platform is not None and other.platform.sys_platform == platform.sys_platform for other in others):
        pairs.append(("platform_machine", platform.platform_machine))
    only = get_marker(" and ".join(f'{name} == "{value}"' for name, value in pairs))
    without = get_marker(" or ".join(f'{name} != "{value}"' for name, value in pairs))
    return only, without


def _restrict_marker(entry: Package, marker: Marker, excluded: list[EnvSpec]) -> None:
    """Narrow the marker of ``entry`` with ``marker``, unless it already excludes ``excluded``."""
    old_marker = entry.candidate.req.marker
    if old_marker is not None and not any(old_marker.matches(target) for target in excluded):
        return
    if old_marker is None and isinstance(entry.marker, BaseMarker) and not entry.marker.is_any():
        env_marker = exclude_multi(Marker(entry.marker), "extras", "dependency_groups")
        if not env_marker.is_any() and not any(env_marker.matches(target) for target in excluded):
            return
    new_marker = marker if old_marker is None else old_marker & marker
    entry.candidate.req = dataclasses.replace(entry.candidate.req, marker=new_marker)


def _full_package_marker(package: Package, project: Project) -> BaseMarker:
    """Combine a package's selection/group marker with its requirement marker."""
    selection_markers: list[BaseMarker] = []
    if isinstance(package.marker, BaseMarker) and not package.marker.is_any():
        selection_markers.append(package.marker)
    if package.candidate.req.groups:
        extras, dependency_groups = project.split_extras_groups(list(package.candidate.req.groups))
        for item in extras:
            selection_markers.append(parse_marker(f"'{normalize_name(item)}' in extras"))
        for item in dependency_groups:
            selection_markers.append(parse_marker(f"'{normalize_name(item)}' in dependency_groups"))
    marker = MarkerUnion.of(*selection_markers) if selection_markers else AnyMarker()
    if package.candidate.req.marker is not None:
        marker = package.candidate.req.marker.inner & marker
    return marker


class LockedRepository(BaseRepository):
    def __init__(
        self,
        lockfile: Mapping[str, Any],
        sources: list[RepositoryConfig],
        environment: BaseEnvironment,
        env_spec: EnvSpec | None = None,
    ) -> None:
        super().__init__(sources, environment, env_spec=env_spec or environment.spec)
        self.packages: dict[CandidateKey, Package] = {}
        self.targets: list[EnvSpec] = []
        self._read_lockfile(lockfile)

    def add_package(self, package: Package) -> None:
        self.packages[self._identify_candidate(package.candidate)] = package

    @cached_property
    def all_candidates(self) -> dict[str, list[Candidate]]:
        """Return a dict of all candidates grouped by the package name."""
        result: dict[str, list[Candidate]] = {}
        for entry in self.packages.values():
            result.setdefault(entry.candidate.identify(), []).append(entry.candidate)
        return result

    @property
    def candidates(self) -> dict[str, Candidate]:
        """Return a dict of candidates for the current environment."""
        result: dict[str, Candidate] = {}
        for entry in self.packages.values():
            can = entry.candidate
            marker = can.req.marker
            if isinstance(entry.marker, BaseMarker) and not entry.marker.is_any():
                env_marker = exclude_multi(Marker(entry.marker), "extras", "dependency_groups")
                if not env_marker.is_any():
                    marker = env_marker if marker is None else marker & env_marker
            if marker and not exclude_multi(marker, "extras", "dependency_groups").matches(self.env_spec):
                continue
            result[can.identify()] = can
        return result

    def _read_lockfile(self, lockfile: Mapping[str, Any]) -> None:
        if lockfile.get("lock-version"):
            return self._read_pylock(lockfile)
        else:
            return self._read_pdm_lock(lockfile)

    def _read_pylock(self, lockfile: Mapping[str, Any]) -> None:
        root = self.environment.project.root
        lockfile_root = self.environment.project.lockfile._path.absolute().parent

        if "targets" in lockfile.get("tool", {}).get("pdm", {}):
            self.targets = [EnvSpec.from_spec(**t) for t in lockfile["tool"]["pdm"]["targets"]]
        else:
            for marker in lockfile.get("environments", []):  # pragma: no cover
                self.targets.append(EnvSpec.from_marker(get_marker(cast(str, marker))))

        with cd(root):
            for package in lockfile.get("packages", []):
                group_marker = AnyMarker()
                package_name = package.pop("name")
                req_dict: dict[str, str | bool] = {}
                if "version" in package:
                    req_dict["version"] = f"=={package['version']}"
                if "marker" in package:
                    group_marker = get_marker(cast(str, package["marker"])).inner
                if vcs := package.get("vcs"):  # pragma: no cover
                    req_dict[vcs["type"]] = vcs["url"]
                    req_dict["ref"] = vcs.get("requested-revision")
                    req_dict["revision"] = vcs.get("commit-id")
                    req_dict["subdirectory"] = vcs.get("subdirectory")
                elif directory := package.get("directory"):  # pragma: no cover
                    req_dict["path"] = directory["path"]
                    req_dict["editable"] = directory.get("editable", False)
                    req_dict["subdirectory"] = directory.get("subdirectory")
                elif archive := package.get("archive"):  # pragma: no cover
                    req_dict["url"] = archive.get("url")
                    req_dict["path"] = archive.get("path")
                    req_dict["subdirectory"] = archive.get("subdirectory")
                req = Requirement.from_req_dict(package_name, req_dict)
                if req.is_file_or_url and req.path and not req.url:  # type: ignore[attr-defined]
                    req.url = root.joinpath(req.path).as_uri()  # type: ignore[attr-defined]
                candidate = Candidate(req=req, name=package_name, version=package.get("version"))
                candidate.requires_python = package.get("requires-python", "")
                if archive := package.get("archive"):
                    link = candidate.link
                    assert link is not None
                    candidate.hashes = [
                        {"url": link.url_without_fragment, "file": link.filename, "hash": f"{algo}:{value}"}
                        for algo, value in archive.get("hashes", {}).items()
                    ]
                for artifact in itertools.chain(
                    package.get("wheels", []), [sdist] if (sdist := package.get("sdist")) else []
                ):
                    algo, hash_value = next(iter(artifact["hashes"].items()))
                    hash_item: FileHash = {"hash": f"{algo}:{hash_value}"}
                    if "path" in artifact:
                        hash_item["url"] = lockfile_root.joinpath(artifact["path"]).as_uri()
                    elif "url" in artifact:
                        hash_item["url"] = artifact["url"]
                    if "name" in artifact:
                        hash_item["file"] = artifact["name"]
                    candidate.hashes.append(hash_item)
                dependencies = package.get("tool", {}).get("pdm", {}).get("dependencies")
                self.packages[self._identify_candidate(candidate)] = Package(candidate, dependencies, "", group_marker)

    def _read_pdm_lock(self, lockfile: Mapping[str, Any]) -> None:
        from pdm.project.lockfile import FLAG_CROSS_PLATFORM, FLAG_STATIC_URLS

        root = self.environment.project.root
        static_urls = FLAG_STATIC_URLS in self.environment.project.lockfile.strategy
        self.targets = [EnvSpec.from_spec(**t) for t in lockfile.get("metadata", {}).get("targets", [])]
        if not self.targets and lockfile:  # pragma: no cover
            # XXX: for reading old lockfiles, to be removed in the future
            if FLAG_CROSS_PLATFORM in self.environment.project.lockfile.strategy:
                self.targets.append(self.environment.allow_all_spec)
            else:
                self.targets.append(self.environment.spec)
        with cd(root):
            for package in lockfile.get("package", []):
                version = package.get("version")
                if version:
                    package["version"] = f"=={version}"
                package_name = package.pop("name")
                req_dict = {
                    k: v
                    for k, v in package.items()
                    if k not in ("dependencies", "requires_python", "summary", "files", "targets")
                }
                req = Requirement.from_req_dict(package_name, req_dict)
                if req.is_file_or_url and req.path and not req.url:  # type: ignore[attr-defined]
                    req.url = root.joinpath(req.path).as_uri()  # type: ignore[attr-defined]
                can = Candidate(req, name=package_name, version=version)
                can.hashes = package.get("files", [])
                if not static_urls and any("url" in f for f in can.hashes):
                    raise PdmException(
                        "Static URLs are not allowed in lockfile unless enabled by `pdm lock --static-urls`."
                    )
                can_id = self._identify_candidate(can)
                can.requires_python = package.get("requires_python", "")
                entry = Package(
                    can,
                    package.get("dependencies", []),
                    package.get("summary", ""),
                )
                self.packages[can_id] = entry

    def _identify_candidate(self, candidate: Candidate) -> CandidateKey:
        url: str | None = None
        if not candidate.req.is_named and candidate.link is not None:
            url = candidate.link.url_without_fragment
            url = self.environment.project.backend.expand_line(cast(str, url))
            if url.startswith("file://"):
                path = posixpath.normpath(url_to_path(url))
                url = Path(path).as_uri()
        return (
            candidate.identify(),
            candidate.version if not url else None,
            url,
            candidate.req.editable,
        )

    def _get_dependencies_from_lockfile(self, candidate: Candidate) -> CandidateMetadata:
        err = (
            f"Missing package {candidate.identify()} from the lockfile, "
            "the lockfile may be broken. Run `pdm lock --update-reuse` to fix it."
        )
        try:
            entry = self.packages[self._identify_candidate(candidate)]
        except KeyError as e:  # pragma: no cover
            raise CandidateNotFound(err) from e

        if entry.dependencies is None:
            raise CandidateNotFound(f"Missing dependencies from the lockfile for package {candidate.identify()}")
        # populate candidate metadata
        if not candidate.name:
            candidate.name = entry.candidate.name
        if not candidate.version:
            candidate.version = entry.candidate.version
        if not candidate.requires_python:
            candidate.requires_python = entry.candidate.requires_python
        deps: list[Requirement] = []
        for line in entry.dependencies:
            deps.append(parse_line(line))
        return CandidateMetadata(deps, candidate.requires_python, entry.summary)

    def dependency_generators(self) -> Iterable[Callable[[Candidate], CandidateMetadata]]:
        return (self._get_dependencies_from_lockfile,)

    def _matching_entries(self, requirement: Requirement) -> Iterable[Package]:
        for key, entry in self.packages.items():
            can_req = entry.candidate.req
            if requirement.name:
                if key[0] != requirement.identify():
                    continue
            else:
                assert isinstance(requirement, FileRequirement)
                if not isinstance(can_req, FileRequirement):
                    continue
                if requirement.path and can_req.path:
                    if requirement.path != can_req.path:
                        continue
                elif key[2] is not None and key[2] != url_without_fragments(requirement.url):
                    continue

            yield entry

    def find_candidates(
        self,
        requirement: Requirement,
        allow_prereleases: bool | None = None,
        ignore_requires_python: bool = False,
        minimal_version: bool = False,
    ) -> Iterable[Candidate]:
        if self.is_this_package(requirement):
            candidate = self.make_this_candidate(requirement)
            if candidate is not None:
                yield candidate
                return
        for entry in self._matching_entries(requirement):
            can = entry.candidate.copy_with(requirement)
            if not requirement.name:
                # make sure can.identify() won't return a randomly-generated name
                requirement.name = can.name
            yield can

    def get_hashes(self, candidate: Candidate) -> list[FileHash]:
        return candidate.hashes

    def evaluate_candidates(self, groups: Collection[str], evaluate_markers: bool = True) -> Iterable[Package]:
        extras, dependency_groups = self.environment.project.split_extras_groups(list(groups))
        excludes = {normalize_name(k) for k in self.environment.project.pyproject.resolution.get("excludes", [])}
        for package in self.packages.values():
            can = package.candidate
            if package.candidate.req.key in excludes:
                continue
            effective_marker = can.req.marker
            if isinstance(package.marker, BaseMarker):
                evaluated_marker = evaluate_marker_groups(package.marker, extras, dependency_groups)
                if evaluated_marker.is_empty():
                    continue
                if not evaluated_marker.is_any():
                    eval_m = Marker(evaluated_marker)
                    effective_marker = eval_m if effective_marker is None else effective_marker & eval_m
            elif not package.marker.evaluate({"extras": set(extras), "dependency_groups": set(dependency_groups)}):
                continue
            if evaluate_markers and effective_marker is not None and not effective_marker.matches(self.env_spec):
                continue
            if can.req.groups and not any(g in can.req.groups for g in groups):
                continue
            if effective_marker != can.req.marker:
                new_can = can.copy_with(dataclasses.replace(can.req, marker=effective_marker))
                yield dataclasses.replace(package, candidate=new_can)
            else:
                yield package

    def merge_result(self, env_spec: EnvSpec, result: Iterable[Package]) -> None:
        is_new_target = env_spec not in self.targets
        previous_targets = list(self.targets)
        if is_new_target:
            self.targets.append(env_spec)
        # Markers are inherited from the requirements only, so a package exclusive to one
        # target can still carry a marker matching the others, e.g. when a platform-specific
        # wheel declares its dependencies unconditionally. Keep such packages out of the
        # targets they were not resolved for.
        markers = _platform_markers(env_spec, previous_targets) if is_new_target and previous_targets else None
        resolved: set[CandidateKey] = set()
        for entry in result:
            key = self._identify_candidate(entry.candidate)
            resolved.add(key)
            existing = self.packages.get(key)
            if existing is None:
                if markers is not None:
                    _restrict_marker(entry, markers[0], previous_targets)
                self.packages[key] = entry
            else:
                if (isinstance(existing.marker, BaseMarker) and not existing.marker.is_any()) or (
                    isinstance(entry.marker, BaseMarker) and not entry.marker.is_any()
                ):
                    merged_marker = _full_package_marker(existing, self.environment.project) | _full_package_marker(
                        entry, self.environment.project
                    )
                    bare_marker, py_spec = Marker(merged_marker).split_pyspec()
                    if py_spec.is_superset(self.environment.python_requires):
                        merged_marker = bare_marker.inner
                    existing.candidate.req = dataclasses.replace(existing.candidate.req, marker=None, groups=[])
                    self.packages[key] = dataclasses.replace(existing, marker=merged_marker)
                else:
                    # merge markers
                    old_marker = existing.candidate.req.marker
                    if old_marker is None or entry.candidate.req.marker is None:
                        new_marker = None
                    else:
                        new_marker = old_marker | entry.candidate.req.marker
                        bare_marker, py_spec = new_marker.split_pyspec()
                        if py_spec.is_superset(self.environment.python_requires):
                            new_marker = bare_marker
                        if new_marker.is_any():
                            new_marker = None
                    # merge groups
                    new_groups = list(set(existing.candidate.req.groups) | set(entry.candidate.req.groups))
                    existing.candidate.req = dataclasses.replace(
                        existing.candidate.req, marker=new_marker, groups=new_groups
                    )
                # merge file hashes
                for file in entry.candidate.hashes:
                    if file not in existing.candidate.hashes:
                        existing.candidate.hashes.append(file)
        # The platform markers can't tell apart targets on the same OS and architecture,
        # e.g. manylinux and musllinux, so excluding the new target that way would drop
        # the packages from the previous targets they were resolved for as well.
        if markers is not None and all(markers[1].matches(target) for target in previous_targets):
            for key, package in self.packages.items():
                if key not in resolved:
                    _restrict_marker(package, markers[1], [env_spec])
        # clear caches
        if "all_candidates" in self.__dict__:
            del self.__dict__["all_candidates"]
