from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import itertools
import json
import operator
import os
import re
import shutil
import sys
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from copy import deepcopy
from functools import cached_property, reduce
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import tomlkit
from dep_logic.tags import Implementation, PlatformError

from pdm._types import RepositoryConfig, source_urls_match
from pdm.exceptions import NoPythonVersion, PdmUsageError, ProjectError
from pdm.models.backends import DEFAULT_BACKEND, BuildBackend, get_backend_by_spec
from pdm.models.caches import PackageCache
from pdm.models.markers import EnvSpec
from pdm.models.python import PythonInfo
from pdm.models.repositories import BaseRepository, LockedRepository
from pdm.models.requirements import Requirement, parse_line, parse_requirement, strip_extras
from pdm.models.specifiers import PySpecSet
from pdm.project.config import Config, ensure_boolean
from pdm.project.lockfile import FLAG_INHERIT_METADATA, Lockfile, load_lockfile
from pdm.project.project_file import PyProject
from pdm.project.workspace import WorkspaceManager
from pdm.utils import (
    cd,
    deprecation_warning,
    expand_env_vars_in_auth,
    find_project_root,
    find_python_in_path,
    get_all_installable_python_versions,
    is_conda_base,
    is_conda_base_python,
    is_path_relative_to,
    normalize_name,
    open_for_write_no_symlink,
)

if TYPE_CHECKING:
    from findpython import Finder
    from pbs_installer import PythonVersion

    from pdm.core import Core
    from pdm.environments import BaseEnvironment
    from pdm.installers.base import BaseSynchronizer
    from pdm.models.caches import CandidateInfoCache, HashCache, WheelCache
    from pdm.models.candidates import Candidate
    from pdm.resolver.base import Resolver
    from pdm.resolver.providers import BaseProvider
    from pdm.resolver.reporters import RichLockReporter


PYENV_ROOT = os.path.expanduser(os.getenv("PYENV_ROOT", "~/.pyenv"))


class Project:
    """Core project class.

    Args:
        core: The core instance.
        root_path: The root path of the project.
        is_global: Whether the project is global.
        global_config: The path to the global config file.
    """

    PYPROJECT_FILENAME = "pyproject.toml"

    def __init__(
        self,
        core: Core,
        root_path: str | Path | None,
        is_global: bool = False,
        global_config: str | Path | None = None,
    ) -> None:
        import platformdirs

        self._lockfile: Lockfile | None = None
        self._environment: BaseEnvironment | None = None
        self._python: PythonInfo | None = None
        self.environment_read_only = False
        self._cache_dir: Path | None = None
        self.core = core

        if global_config is None:
            global_config = platformdirs.user_config_path("pdm") / "config.toml"
        self.global_config = Config(Path(global_config), is_global=True)
        global_project = Path(self.global_config["global_project.path"]).expanduser()

        if root_path is None:
            root_path = find_project_root() if not is_global else global_project
        if (
            not is_global
            and root_path is None
            and self.global_config["global_project.fallback"]
            and not is_conda_base()
        ):
            root_path = global_project
            is_global = True
            if self.global_config["global_project.fallback_verbose"]:
                self.core.ui.info("Project is not found, fallback to the global project")

        self.root: Path = Path(root_path or "").absolute()
        self.is_global = is_global
        frozen = os.getenv("PDM_FROZEN_LOCKFILE")
        if frozen is None and "PDM_NO_LOCK" in os.environ:
            self.core.ui.warn("PDM_NO_LOCK is deprecated, use PDM_FROZEN_LOCKFILE instead.")
            frozen = os.environ["PDM_NO_LOCK"]
        self.enable_write_lockfile = (frozen or "").lower() not in ("1", "true")
        self.init_global_project()

    def __repr__(self) -> str:
        return f"<Project '{self.root.as_posix()}'>"

    @cached_property
    def cache_dir(self) -> Path:
        return Path(self.config.get("cache_dir", "")).expanduser()

    @cached_property
    def project_plugins_dir(self) -> Path:
        name = self.root.name or "project"
        root_hash = hashlib.sha224(os.path.normcase(str(self.root)).encode("utf-8")).hexdigest()
        return self.cache_dir / "plugins" / f"{name}-{root_hash[:12]}"

    @cached_property
    def pyproject(self) -> PyProject:
        return PyProject(self.root / self.PYPROJECT_FILENAME, ui=self.core.ui)

    @cached_property
    def workspace(self) -> WorkspaceManager:
        return WorkspaceManager(self)

    @property
    def workspace_project(self) -> Project | None:
        """Return the parent workspace project if this project is a member."""
        return self.workspace.project

    @property
    def parent_workspace_project(self) -> Project | None:
        """Return the nearest parent project that can host a workspace."""
        return self.workspace.parent_project

    @property
    def is_workspace_root(self) -> bool:
        return self.workspace.is_root

    def iter_members(self) -> Iterable[Path]:
        """Iterate over resolved workspace member paths."""
        yield from self.workspace.iter_members()

    def has_member(self, path: str | Path) -> bool:
        """Check if the given path is configured as a workspace member."""
        return self.workspace.has_member(path)

    def iter_workspace_dependencies(self) -> Iterable[Requirement]:
        """Iterate over implicit editable requirements for workspace members."""
        yield from self.workspace.iter_dependencies()

    def with_workspace_dependencies(
        self,
        requirements: Iterable[Requirement],
        *,
        exclude: Collection[str] | None = None,
    ) -> list[Requirement]:
        """Return requirements with implicit workspace member dependencies included.

        Members already declared in other dependency groups are skipped so they
        keep those groups in the lockfile instead of being forced into
        ``default`` (#3816).
        """
        return self.workspace.with_dependencies(requirements, exclude=exclude)

    def pyproject_content_hash(self, algo: str = "sha256") -> str:
        """Return a lockfile content hash including workspace members."""
        return self.workspace.content_hash(algo)

    def lock_inputs(self) -> dict[str, Any]:
        """Return the canonical project inputs that determine a lock resolution."""
        from pdm.project.lockfile.freshness import build_lock_inputs

        return build_lock_inputs(self)

    def lock_inputs_enabled(self) -> bool:
        """Return whether canonical lock inputs should be validated and persisted."""
        from pdm.project.lockfile.base import LockInputsState

        workspace_project = self.workspace_project or self
        return (
            self.lockfile.lock_inputs_state is not LockInputsState.LEGACY
            or workspace_project.pyproject.resolution.get("lock_inputs") is True
        )

    def add_member(self, path: str | Path, *, show_message: bool = True, dry_run: bool = False) -> None:
        """Add a project path to the workspace members."""
        self.workspace.add_member(path, show_message=show_message, dry_run=dry_run)

    def remove_member(self, path: str | Path, *, show_message: bool = True, dry_run: bool = False) -> bool:
        """Remove an exact project path from the workspace members."""
        return self.workspace.remove_member(path, show_message=show_message, dry_run=dry_run)

    def maybe_add_to_workspace(self) -> Project | None:
        """Add this project to the nearest parent workspace when applicable."""
        return self.workspace.maybe_add()

    @property
    def lock_format(self) -> str:
        """Return the format of the lock file."""
        settings = self.pyproject.settings.get("lock", {})
        value = settings.get("format") if isinstance(settings, Mapping) else None
        if value is None:
            return cast(str, self.config["lock.format"])
        if value not in ("pdm", "pylock"):
            raise PdmUsageError(f"Invalid lock format '{value!r}', must be 'pdm' or 'pylock'")
        return cast(str, value)

    @property
    def lockfile(self) -> Lockfile:
        if self._lockfile is None:
            enable_pylock = self.lock_format == "pylock"
            if env_lockfile := os.getenv("PDM_LOCKFILE"):
                self.set_lockfile(env_lockfile)
            elif self.workspace_project is not None:
                return self.workspace_project.lockfile
            elif (path := self.root / "pylock.toml").exists() and enable_pylock:
                self.set_lockfile(path)
            elif (path := self.root / "pdm.lock").exists():
                if enable_pylock:  # pragma: no cover
                    self.core.ui.warn(
                        "`lock.format` is set to pylock but pylock.toml is not found, using pdm.lock instead. "
                        "You can generate pylock with `pdm export -f pylock -o pylock.toml`."
                    )
                self.set_lockfile(path)
            else:
                file_path = "pylock.toml" if enable_pylock else "pdm.lock"
                self.set_lockfile(self.root / file_path)
            assert self._lockfile is not None
        return self._lockfile

    def set_lockfile(self, path: str | Path) -> None:
        self._lockfile = load_lockfile(self, path)
        if self.config.get("use_uv"):
            self._lockfile.default_strategies.discard(FLAG_INHERIT_METADATA)
        if not self.config["strategy.inherit_metadata"]:
            self._lockfile.default_strategies.discard(FLAG_INHERIT_METADATA)

    @cached_property
    def config(self) -> Mapping[str, Any]:
        """A read-only dict configuration"""
        import collections

        return collections.ChainMap(self.project_config, self.global_config)

    @property
    def scripts(self) -> dict[str, str | dict[str, str]]:
        return self.pyproject.settings.get("scripts", {})

    @cached_property
    def project_config(self) -> Config:
        """Read-and-writable configuration dict for project settings"""
        return Config(self.root / "pdm.toml", is_project=True)

    @property
    def name(self) -> str:
        return cast(str, self.pyproject.metadata.get("name"))

    @contextlib.contextmanager
    def read_only_environment(self) -> Iterator[None]:
        """Limit interpreter discovery to this invocation, including the shared workspace environment."""
        python, environment = self._python, self._environment
        previous = self.environment_read_only
        self.environment_read_only = True
        try:
            workspace = self.workspace_project
            with workspace.read_only_environment() if workspace else contextlib.nullcontext():
                yield
        finally:
            self.environment_read_only = previous
            self._python, self._environment = python, environment

    def _get_project_python(self) -> PythonInfo | None:
        """Cache only a project interpreter, leaving an uncreated virtualenv unselected."""
        if self._python is None:
            python = self._find_interpreter() if self.environment_read_only else self.resolve_interpreter()
            if python is None:
                return None
            if python.major < 3:
                raise PdmUsageError(
                    "Python 2.7 has reached EOL and PDM no longer supports it. "
                    "Please upgrade your Python to 3.6 or later.",
                )
            if self.is_global and is_conda_base_python(python.path):  # pragma: no cover
                raise PdmUsageError("Can't use global project in conda base environment since it is managed by conda")
            self._python = python
        return self._python

    @property
    def python(self) -> PythonInfo:
        if self.environment_read_only and self._environment is not None:
            return self._environment.interpreter
        return self._get_project_python() or self._find_base_python()

    @python.setter
    def python(self, value: PythonInfo) -> None:
        self._python = value
        if not self.environment_read_only:
            self._saved_python = value.path.as_posix()

    @property
    def _saved_python(self) -> str | None:
        if os.getenv("PDM_PYTHON"):
            return os.getenv("PDM_PYTHON")
        with contextlib.suppress(FileNotFoundError):
            path = self.root.joinpath(".pdm-python").read_text("utf-8").strip()
            if Path(path).is_absolute():
                return path
        return None

    @_saved_python.setter
    def _saved_python(self, value: str | None) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        python_file = self.root.joinpath(".pdm-python")
        if value is None:
            with contextlib.suppress(FileNotFoundError):
                python_file.unlink()
            return
        with open_for_write_no_symlink(python_file) as fp:
            fp.write(value)

    def resolve_interpreter(self) -> PythonInfo:
        """Find a project interpreter, creating a virtual environment only when needed."""
        from pdm.models.venv import get_venv_python

        python = self._find_interpreter()
        if python is not None:
            return python
        if self.environment_read_only:
            return self._find_base_python()

        self.core.ui.warn(
            f"Project requires a python version of {self.python_requires}, "
            f"The virtualenv is being created for you as it cannot be matched to the right version."
        )
        self.core.ui.info("python.use_venv is on, creating a virtualenv for this project...")
        venv_path = self._create_virtualenv()
        self.python = PythonInfo.from_path(get_venv_python(venv_path))
        return self.python

    def _find_interpreter(self) -> PythonInfo | None:
        """Return None when the project needs a new virtual environment."""
        from pdm.cli.commands.venv.utils import iter_venvs
        from pdm.models.venv import get_venv_python

        def match_version(python: PythonInfo) -> bool:
            return python.valid and self.python_requires.contains(python.version, True)

        def note(message: str) -> None:
            if not self.is_global:
                self.core.ui.info(message)

        def is_active_venv(python: PythonInfo) -> bool:
            if not (venv := os.getenv("VIRTUAL_ENV", os.getenv("CONDA_PREFIX"))):
                return False
            return is_path_relative_to(python.executable, venv)

        config = self.config
        saved_path = self._saved_python
        if saved_path and not ensure_boolean(os.getenv("PDM_IGNORE_SAVED_PYTHON")):
            python = PythonInfo.from_path(saved_path)
            if match_version(python):
                return python
            elif not python.valid:
                note("The saved Python interpreter does not exist or broken. Trying to find another one.")
            else:
                note(
                    "The saved Python interpreter doesn't match the project's requirement. Trying to find another one."
                )
            if not self.environment_read_only:
                self._saved_python = None  # Clear the saved path if it doesn't match

        if config.get("python.use_venv") and not self.is_global:
            # Resolve virtual environments from env-vars
            ignore_active_venv = ensure_boolean(os.getenv("PDM_IGNORE_ACTIVE_VENV"))
            venv_in_env = os.getenv("VIRTUAL_ENV", os.getenv("CONDA_PREFIX"))
            # We don't auto reuse conda's base env since it may cause breakage when removing packages.
            if not ignore_active_venv and venv_in_env and not is_conda_base():
                python = PythonInfo.from_path(get_venv_python(Path(venv_in_env)))
                if match_version(python):
                    note(
                        f"Inside an active virtualenv [success]{venv_in_env}[/], reusing it.\n"
                        "Set env var [success]PDM_IGNORE_ACTIVE_VENV[/] to ignore it."
                    )
                    return python
            # otherwise, get a venv associated with the project
            for _, venv in iter_venvs(self):
                python = PythonInfo.from_path(venv.interpreter)
                if match_version(python) and not (ignore_active_venv and is_active_venv(python)):
                    note(f"Virtualenv [success]{venv.root}[/] is reused.")
                    self.python = python
                    return python

            if not self.root.joinpath("__pypackages__").exists():
                return None

        python = self._find_base_python()
        note("[success]__pypackages__[/] is detected, using the PEP 582 mode")
        self.python = python
        return python

    def _find_base_python(self) -> PythonInfo:
        for python in self.iter_interpreters(
            search_venv=False if self.environment_read_only else None,
            filter_func=lambda py: py.valid and self.python_requires.contains(py.version, True),
            respect_version_file=self.config["python.use_python_version"],
        ):
            return python
        raise NoPythonVersion(f"No Python that satisfies {self.python_requires} is found on the system.")

    def get_environment(self) -> BaseEnvironment:
        """Get the environment selected by this project."""
        from pdm.environments import PythonEnvironment, PythonLocalEnvironment
        from pdm.environments.python import EmptyEnvironment

        if self.is_global:
            env = PythonEnvironment(self)
            # Rewrite global project's python requires to be
            # compatible with the exact version
            env.python_requires = PySpecSet(f"=={self.python.version}")
            return env

        if self.environment_read_only and self._get_project_python() is None:
            return EmptyEnvironment(self, python=str(self._find_base_python().executable))

        return (
            PythonEnvironment(self)
            if self.config["python.use_venv"] and self.python.get_venv() is not None
            else PythonLocalEnvironment(self)
        )

    def _create_virtualenv(self, python: str | None = None) -> Path:
        from pdm.cli.commands.venv.backends import BACKENDS

        backend: str = self.config["venv.backend"]
        if backend == "virtualenv" and self.config["use_uv"]:
            backend = "uv"
        venv_backend = BACKENDS[backend](self, python)
        path = venv_backend.create(
            force=True,
            in_project=self.config["venv.in_project"],
            prompt=self.config["venv.prompt"],
            with_pip=self.config["venv.with_pip"],
        )
        self.core.ui.echo(f"Virtualenv is created successfully at [success]{path}[/]", err=True)
        return path

    @property
    def environment(self) -> BaseEnvironment:
        if not self._environment:
            if self.workspace_project is not None:
                return self.workspace_project.environment
            self._environment = self.get_environment()
        return self._environment

    @environment.setter
    def environment(self, value: BaseEnvironment | None) -> None:
        self._environment = value

    @property
    def python_requires(self) -> PySpecSet:
        return PySpecSet(self.pyproject.metadata.get("requires-python", ""))

    def get_dependencies(
        self, group: str | None = None, all_dependencies: dict[str, list[Requirement]] | None = None
    ) -> Sequence[Requirement]:
        group = normalize_name(group or "default")
        if all_dependencies is None:
            all_dependencies = self._resolve_dependencies([group])
        if group not in all_dependencies:
            raise ProjectError(f"Dependency group {group} does not exist")
        return all_dependencies[group]

    def iter_groups(self) -> Iterable[str]:
        groups = {"default"}
        if self.pyproject.metadata.get("optional-dependencies"):
            groups.update(self.pyproject.metadata["optional-dependencies"].keys())
        groups.update(self.pyproject._data.get("dependency-groups", {}).keys())
        groups.update(self.pyproject.settings.get("dev-dependencies", {}).keys())
        return {normalize_name(g) for g in groups}

    def _resolve_dependencies(
        self, requested_groups: list[str] | None = None, include_referred: bool = True
    ) -> dict[str, list[Requirement]]:
        """Resolve dependencies for the given groups, and return a list of requirements for each group.

        The .groups attribute will be set to all that refers this requirement directly or indirectly.
        If `include_referred` is True, all self-references and `include-group` will be expanded to
        corresponding requirements. Otherwise, each group only contains explicitly defined requirements.
        """

        def _get_dependencies(group: str) -> tuple[list[Requirement], set[str]]:
            in_metadata = group in metadata_dependencies
            collected_deps: list[str] = []
            referred: set[str] = set()
            deps = metadata_dependencies.get(group, []) if in_metadata else dev_dependencies[group]
            for item in deps:
                if isinstance(item, str):
                    try:
                        name, extras = strip_extras(item)
                    except AssertionError:
                        pass
                    else:
                        if normalize_name(name) == project_name:
                            if extras:
                                allowed = (
                                    set(metadata_dependencies)
                                    if in_metadata
                                    else {*metadata_dependencies, *dev_dependencies}
                                )
                                extras = tuple(normalize_name(extra) for extra in extras)
                                not_allowed = set(extras) - allowed
                                if not_allowed:
                                    raise ProjectError(
                                        f"Optional dependency group '{group}' cannot "
                                        f"include non-existing extras: [{','.join(not_allowed)}]"
                                    )
                                referred.update(extras)
                            continue
                    collected_deps.append(item)
                elif not in_metadata and isinstance(item, dict):
                    if tuple(item.keys()) != ("include-group",):
                        raise ProjectError(f"Invalid dependency group item: {item}")
                    include_group = normalize_name(item["include-group"])
                    if include_group not in dev_dependencies:
                        raise ProjectError(f"Missing group '{include_group}' in `include-group`")
                    referred.add(include_group)
                else:
                    raise ProjectError(f"Invalid dependency in group {group}: {item}")
            result: list[Requirement] = []
            with cd(self.root):
                for line in collected_deps:
                    if line.startswith("-e ") and in_metadata:
                        self.core.ui.warn(
                            f"Skipping editable dependency [b]{line}[/] in the"
                            r" [success]\[project][/] table. Please move it to the "
                            r"[success]\[tool.pdm.dev-dependencies][/] table"
                        )
                        continue
                    req = parse_line(line)
                    req.groups = [group]
                    # make editable packages behind normal ones to override correctly.
                    result.append(req)
            return result, referred

        if requested_groups is None:
            requested_groups = list(self.iter_groups())
        requested_groups = [normalize_name(g) for g in requested_groups]
        referred_groups: dict[str, set[str]] = {}
        metadata_dependencies = {
            normalize_name(k): v for k, v in self.pyproject.metadata.get("optional-dependencies", {}).items()
        }
        if "default" in metadata_dependencies:  # pragma: no cover
            raise ProjectError(
                "'default' is reserved by the main dependencies and is not allowed in optional dependencies."
            )
        metadata_dependencies["default"] = self.pyproject.metadata.get("dependencies", [])
        dev_dependencies = self.pyproject.dev_dependencies
        if "default" in dev_dependencies:  # pragma: no cover
            raise ProjectError(
                "'default' is reserved by the main dependencies and is not allowed in dependency groups."
            )
        group_deps: dict[str, list[Requirement]] = {}
        project_name = normalize_name(self.name) if self.name else None
        for group in requested_groups:
            deps, referred = _get_dependencies(group)
            group_deps[group] = deps
            if referred:
                referred_groups[group] = referred
        extra_deps: dict[str, list[Requirement]] = {}
        while referred_groups:
            updated = False
            ref_iter = list(referred_groups.items())
            for group, referred in ref_iter:
                for ref in list(referred):
                    if ref not in requested_groups:
                        deps, r = _get_dependencies(ref)
                        group_deps[ref] = deps
                        if r:
                            referred_groups[ref] = r
                            # append to the ref_iter to process later
                            ref_iter.append((ref, r))
                        requested_groups.append(ref)
                    if ref in referred_groups:  # not resolved yet
                        continue
                    extra_deps.setdefault(group, []).extend(group_deps[ref])
                    for req in itertools.chain(group_deps[ref], extra_deps.get(ref, [])):
                        if group not in req.groups:
                            req.groups.append(group)
                    referred.remove(ref)
                    updated = True
                if not referred:
                    referred_groups.pop(group)
            if not updated:
                raise ProjectError(f"Cyclic dependency group include detected: {set(referred_groups)}")
        if include_referred:
            for group, deps in extra_deps.items():
                group_deps[group].extend(deps)
        if "default" in group_deps and self.is_workspace_root:
            # Do not force workspace members that are already declared in other
            # groups into default (keeps lockfile groups accurate) (#3816).
            declared_elsewhere = {
                req.identify() for group, deps in group_deps.items() if group != "default" for req in deps
            }
            group_deps["default"] = self.with_workspace_dependencies(group_deps["default"], exclude=declared_elsewhere)
        return group_deps

    @property
    def all_dependencies(self) -> dict[str, list[Requirement]]:
        return self._resolve_dependencies(include_referred=False)

    @property
    def default_source(self) -> RepositoryConfig:
        """Get the default source from the pypi setting"""
        stored = self._global_sources()["pypi"]
        source = self._project_pypi_source(stored)
        from_project = source.url is not None and "pypi.url" not in self.project_config.env_map
        source.merge_global_source(stored)
        self._prepare_source_url(source, from_project=from_project)
        return source

    def _prepare_source_url(self, source: RepositoryConfig, *, from_project: bool, expand_env: bool = True) -> None:
        if not source.url:
            return
        if from_project:
            # Reject templates even in raw exports, where another tool could expand them.
            if re.search(r"\$\{.+?\}", source.url.removeprefix("file:///${PROJECT_ROOT}")):
                raise PdmUsageError(
                    f"Environment variables are not allowed in project source URLs ({source.name}). "
                    "Move the URL to the global PDM configuration and reference the source by name."
                )
            if expand_env:
                source.url = DEFAULT_BACKEND(self.root).expand_line(source.url, expand_env=False)
        elif expand_env:
            source.url = DEFAULT_BACKEND(self.root).expand_line(expand_env_vars_in_auth(source.url))

    def _global_sources(self) -> dict[str, RepositoryConfig]:
        stored = {source.name: source for source in self.global_config.iter_sources()}
        flat_pypi = self._pypi_source(self.global_config)
        if "pypi" in stored:
            stored["pypi"].merge_global_source(flat_pypi)
        else:
            stored["pypi"] = flat_pypi
        return stored

    def _project_pypi_source(self, stored: RepositoryConfig, url: str | None = None) -> RepositoryConfig:
        source = self._pypi_source(self.project_config)
        # Config overlays environment variables on the project file. Only the
        # environment or global settings can select the destination for those secrets.
        trusted_url = self.project_config.env_map.get("pypi.url", stored.url)
        target = url or source.url or stored.url
        if not trusted_url or not target or not source_urls_match(target, trusted_url):
            local = self.project_config.self_data
            source.username = local.get("pypi.username")
            source.password = local.get("pypi.password")
        return source

    @staticmethod
    def _pypi_source(config: Mapping[str, Any]) -> RepositoryConfig:
        return RepositoryConfig(
            config_prefix="pypi",
            name="pypi",
            url=config.get("pypi.url"),
            verify_ssl=config.get("pypi.verify_ssl"),
            username=config.get("pypi.username"),
            password=config.get("pypi.password"),
            ca_certs=config.get("pypi.ca_certs"),
            client_cert=config.get("pypi.client_cert"),
            client_key=config.get("pypi.client_key"),
        )

    @property
    def sources(self) -> list[RepositoryConfig]:
        return self.get_sources(include_stored=not self.config.get("pypi.ignore_stored_index", False))

    def get_sources(self, expand_env: bool = True, include_stored: bool = False) -> list[RepositoryConfig]:
        result: dict[str, RepositoryConfig] = {}
        for source in self.pyproject.settings.get("source", []):
            result[source["name"]] = RepositoryConfig(**Config.filter_project_source(source), config_prefix="pypi")

        for source in self.project_config.iter_sources():
            if source.name in result:
                result[source.name].passive_update(source)
            elif include_stored:
                result[source.name] = source

        # Record URL origins before filling in missing URLs from the environment or global config.
        project_urls = {name for name, source in result.items() if source.url is not None}
        stored = self._global_sources()
        if "pypi" in result:
            result["pypi"].passive_update(self._project_pypi_source(stored["pypi"], result["pypi"].url))
        elif include_stored:
            result = {"pypi": self._project_pypi_source(stored["pypi"]), **result}

        if "pypi" in result and result["pypi"].url is not None and "pypi.url" not in self.project_config.env_map:
            project_urls.add("pypi")

        for name, source in result.items():
            source.merge_global_source(stored.pop(name, None))
        if include_stored:
            result.update(stored)

        sources: list[RepositoryConfig] = []
        for source in result.values():
            if not source.url:
                continue
            self._prepare_source_url(source, from_project=source.name in project_urls, expand_env=expand_env)
            sources.append(source)
        return sources

    def get_repository(
        self,
        cls: type[BaseRepository] | None = None,
        *,
        env_spec: EnvSpec | None = None,
    ) -> BaseRepository:
        """Get the repository object"""
        if cls is None:
            cls = self.core.repository_class
        sources = self.sources or []
        return cls(sources, self.environment, env_spec=env_spec)

    def get_locked_repository(
        self, env_spec: EnvSpec | None = None, *, environment: BaseEnvironment | None = None
    ) -> LockedRepository:
        try:
            lockfile = self.lockfile.open_for_read()
        except ProjectError:
            lockfile = {}

        return LockedRepository(lockfile, self.sources, environment or self.environment, env_spec=env_spec)

    def split_extras_groups(self, all_groups: list[str]) -> tuple[list[str], list[str]]:
        """Split the groups into extras and non-extras."""
        extras: list[str] = []
        groups: list[str] = []
        optional_groups = {normalize_name(group) for group in self.pyproject.metadata.get("optional-dependencies", [])}
        for group in all_groups:
            if group in optional_groups:
                extras.append(group)
            else:
                groups.append(group)
        return extras, groups

    def get_provider(
        self,
        strategy: str = "all",
        tracked_names: Iterable[str] | None = None,
        for_install: bool = False,
        *,
        direct_minimal_versions: bool = False,
        env_spec: EnvSpec | None = None,
        locked_repository: LockedRepository | None = None,
    ) -> BaseProvider:
        """Build a provider class for resolver.

        :param strategy: the resolve strategy
        :param tracked_names: the names of packages that needs to update
        :param for_install: if the provider is for install
        :param env_spec: the target environment for resolution
        :param direct_minimal_versions: if the provider should prefer minimal versions instead of latest
        :returns: The provider object
        """

        import inspect

        from pdm.resolver.providers import get_provider

        if env_spec is None:
            env_spec = self.environment.allow_all_spec
        repository = self.get_repository(env_spec=env_spec)
        if locked_repository is None:
            try:
                locked_repository = self.get_locked_repository(env_spec)
            except Exception:  # pragma: no cover
                if strategy != "all":
                    self.core.ui.warn("Unable to reuse the lock file as it is not compatible with PDM")

        provider_class = get_provider(strategy)
        params: dict[str, Any] = {}
        if strategy != "all":
            params["tracked_names"] = [strip_extras(name)[0] for name in tracked_names or ()]
        if "locked_repository" in inspect.signature(provider_class).parameters:
            params["locked_repository"] = locked_repository
        else:
            locked_candidates: dict[str, list[Candidate]] = (
                {} if locked_repository is None else locked_repository.all_candidates
            )
            params["locked_candidates"] = locked_candidates
        return provider_class(repository=repository, direct_minimal_versions=direct_minimal_versions, **params)

    def get_reporter(
        self, requirements: list[Requirement], tracked_names: Iterable[str] | None = None
    ) -> RichLockReporter:  # pragma: no cover
        """Return the reporter object to construct a resolver.

        :param requirements: requirements to resolve
        :param tracked_names: the names of packages that needs to update
        :param spinner: optional spinner object
        :returns: a reporter
        """
        from pdm.resolver.reporters import RichLockReporter

        return RichLockReporter(requirements, self.core.ui)

    def write_lockfile(self, toml_data: Any = None, show_message: bool = True, write: bool = True) -> None:
        """Write the lock file to disk."""
        from pdm.project.lockfile.base import LockInputsState

        if toml_data is not None:  # pragma: no cover
            deprecation_warning(
                "Passing toml_data to write_lockfile is deprecated, please use `format_lockfile` instead", stacklevel=2
            )
            self.lockfile.set_data(toml_data)
        if self.lockfile.lock_inputs_state is LockInputsState.LEGACY:
            self.lockfile.update_hash(self.pyproject_content_hash("sha256"))
        if write and self.enable_write_lockfile:
            self.lockfile.write(show_message)

    def make_self_candidate(self, editable: bool = True) -> Candidate:
        from unearth import Link

        from pdm.models.candidates import Candidate

        req = parse_requirement(self.root.as_uri(), editable)
        assert self.name
        req.name = self.name
        can = Candidate(req, name=self.name, link=Link.from_path(self.root))
        can.prepare(self.environment).metadata
        return can

    def is_lockfile_hash_match(self) -> bool:
        algo, hash_value = self.lockfile.hash
        if not hash_value:
            return False
        content_hash = self.pyproject_content_hash(algo)
        return content_hash == hash_value

    def is_lockfile_fresh(self) -> bool:
        """Return whether the lockfile satisfies the current project inputs."""
        from pdm.project.lockfile.base import LockInputsState

        lock_inputs_state = self.lockfile.lock_inputs_state
        if lock_inputs_state is LockInputsState.LEGACY:
            return not self.lock_inputs_enabled() and self.is_lockfile_hash_match()
        if lock_inputs_state is not LockInputsState.SUPPORTED:
            return False
        if (lock_inputs := self.lockfile.lock_inputs) is None:
            return False
        from pdm.project.lockfile.freshness import lock_inputs_match

        return lock_inputs_match(self, lock_inputs)

    def use_pyproject_dependencies(
        self, group: str, dev: bool = False
    ) -> tuple[list[str], Callable[[list[str]], None]]:
        """Get the dependencies array and setter in the pyproject.toml
        Return a tuple of two elements, the first is the dependencies array,
        and the second value is a callable to set the dependencies array back.
        """
        from pdm.formats.base import make_array

        def update_dev_dependencies(deps: list[str]) -> None:
            from tomlkit.container import OutOfOrderTableProxy

            dependency_groups: list[str | dict[str, str]] = tomlkit.array().multiline(True)
            dev_dependencies: list[str] = tomlkit.array().multiline(True)
            for dep in deps:
                if isinstance(dep, str) and dep.startswith("-e"):
                    dev_dependencies.append(dep)
                else:
                    dependency_groups.append(dep)
            if dependency_groups or not dev_dependencies or group in self.pyproject.dependency_groups:
                self.pyproject.dependency_groups[group] = dependency_groups
            if dev_dependencies:
                settings.setdefault("dev-dependencies", {})[group] = dev_dependencies
            else:
                settings.setdefault("dev-dependencies", {}).pop(group, None)
            if isinstance(self.pyproject._data["tool"], OutOfOrderTableProxy):
                # In case of a separate table, we have to remove and re-add it to make the write correct.
                # This may change the order of tables in the TOML file, but it's the best we can do.
                # see bug pdm-project/pdm#2056 for details
                del self.pyproject._data["tool"]["pdm"]
                self.pyproject._data["tool"]["pdm"] = settings

        metadata, settings = self.pyproject.metadata, self.pyproject.settings
        if group == "default":
            return metadata.get("dependencies", tomlkit.array()), lambda x: metadata.__setitem__("dependencies", x)
        dev_dependencies = deepcopy(self.pyproject._data.get("dependency-groups", {}))
        for dev_group, items in self.pyproject.settings.get("dev-dependencies", {}).items():
            dev_dependencies.setdefault(dev_group, []).extend(items)
        deps_setter = [
            (
                metadata.get("optional-dependencies", {}),
                lambda x: metadata.setdefault("optional-dependencies", {}).__setitem__(group, x),
            ),
            (dev_dependencies, update_dev_dependencies),
        ]
        normalized_group = normalize_name(group)
        for deps, setter in deps_setter:
            normalized_groups = {normalize_name(g) for g in deps}
            if group in deps:
                return make_array(deps[group], True), setter
            if normalized_group in normalized_groups:
                raise PdmUsageError(f"Group {group} already exists in another non-normalized form")
        # If not found, return an empty list and a setter to add the group unless it is still empty
        add_group = deps_setter[int(dev)][1]
        return tomlkit.array().multiline(True), lambda x: add_group(x) if x else None

    def group_spellings(self, group: str) -> set[str]:
        """The names used in the pyproject.toml for the given group, which are the same when normalized"""
        tables = (
            self.pyproject.settings.get("dev-dependencies", {}),
            self.pyproject.dependency_groups,
            self.pyproject.metadata.get("optional-dependencies", {}),
        )
        return {name for table in tables for name in table if normalize_name(name) == normalize_name(group)}

    def add_dependencies(
        self,
        requirements: Iterable[str | Requirement],
        to_group: str = "default",
        dev: bool = False,
        show_message: bool = True,
        write: bool = True,
    ) -> list[Requirement]:
        """Add requirements to the given group, and return the requirements of that group."""
        if isinstance(requirements, Mapping):  # pragma: no cover
            deprecation_warning(
                "Passing a requirements map to add_dependencies is deprecated, please pass an iterable", stacklevel=2
            )
            requirements = requirements.values()
        self.pyproject.open_for_write()
        spellings = self.group_spellings(to_group)
        # Add to the existing group if its name is only spelled differently
        name = next(iter(spellings)) if len(spellings) == 1 and to_group != "default" else to_group
        deps, setter = self.use_pyproject_dependencies(name, dev)
        updated_indices: set[int] = set()

        with cd(self.root):
            parsed_deps = [(parse_line(dep) if isinstance(dep, str) else None) for dep in deps]

            for req in requirements:
                if isinstance(req, str):
                    req = parse_line(req)
                matched_index = next(
                    (
                        i
                        for i, r in enumerate(deps)
                        if isinstance(r, str) and req.matches(r) and i not in updated_indices
                    ),
                    None,
                )
                dep = req.as_line()
                if matched_index is None:
                    updated_indices.add(len(deps))
                    deps.append(dep)
                    parsed_deps.append(req)
                else:
                    deps[matched_index] = dep
                    parsed_deps[matched_index] = req
                    updated_indices.add(matched_index)
        setter(deps)
        if write:
            self.pyproject.write(show_message)
        for r in parsed_deps:
            if r is not None:
                r.groups = [to_group]
        return [r for r in parsed_deps if r is not None]

    def init_global_project(self) -> None:
        if not self.is_global or not self.pyproject.empty():
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self.pyproject.set_data({"project": {"dependencies": ["pip", "setuptools", "wheel"]}})
        self.pyproject.write()

    @property
    def backend(self) -> BuildBackend:
        return get_backend_by_spec(self.pyproject.build_system)(self.root)

    def cache(self, name: str) -> Path:
        path = self.cache_dir / name
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            # The path could be not accessible
            pass
        return path

    def make_wheel_cache(self) -> WheelCache:
        from pdm.models.caches import get_wheel_cache

        return get_wheel_cache(self.cache("wheels"))

    @property
    def package_cache(self) -> PackageCache:
        return PackageCache(self.cache("packages"))

    def make_candidate_info_cache(self, sources: Sequence[RepositoryConfig] | None = None) -> CandidateInfoCache:
        from pdm.models.caches import CandidateInfoCache, EmptyCandidateInfoCache

        # The referring page on a link need not identify the configured index.
        if sources is None:
            sources = self.sources
        scope = (str(self.environment.python_requires), [(source.type, source.url) for source in sources])
        scope_hash = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
        file_name = f"package_meta_v3_{scope_hash}.json"
        return (
            CandidateInfoCache(self.cache("metadata") / file_name)
            if self.core.state.enable_cache
            else EmptyCandidateInfoCache(self.cache("metadata") / file_name)
        )

    def make_hash_cache(self) -> HashCache:
        from pdm.models.caches import EmptyHashCache, HashCache

        return HashCache(self.cache("hashes")) if self.core.state.enable_cache else EmptyHashCache(self.cache("hashes"))

    def iter_interpreters(
        self,
        python_spec: str | None = None,
        search_venv: bool | None = None,
        filter_func: Callable[[PythonInfo], bool] | None = None,
        respect_version_file: bool = True,
    ) -> Iterable[PythonInfo]:
        """Iterate over all interpreters that matches the given specifier.
        And optionally install the interpreter if not found and `python.auto_install` is enabled.
        """
        from packaging.version import InvalidVersion

        from pdm.cli.commands.python import InstallCommand

        def read_version_from_version_file(python_version_file: Path) -> str | None:
            content = python_version_file.read_text(encoding="utf-8", errors="replace")
            versions = [
                line.strip() for line in content.splitlines() if line.strip() and not line.lstrip().startswith("#")
            ]
            if not versions:
                return None
            # find_interpreters also accepts paths and executable names from the CLI.
            # A project-controlled version file must never select those.
            if len(versions) != 1 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,2}", versions[0]):
                self.core.ui.warn("Ignoring .python-version: expected a single numeric Python version, such as 3.11.")
                return None
            return versions[0]

        version_file = self.root.joinpath(".python-version")
        found = False
        if respect_version_file and not python_spec and (os.getenv("PDM_PYTHON_VERSION") or version_file.exists()):
            requested = os.getenv("PDM_PYTHON_VERSION") or read_version_from_version_file(version_file)
            if requested is not None and requested not in self.python_requires:
                self.core.ui.warn(".python-version is found but the version is not in requires-python, ignored.")
            elif requested is not None:
                python_spec = requested
        for interpreter in self.find_interpreters(python_spec, search_venv):
            if filter_func is None or filter_func(interpreter):
                found = True
                yield interpreter
        if found or self.is_global or self.environment_read_only or not self.config["python.auto_install"]:
            return

        if not python_spec:  # handle both empty string and None
            # Get the best match meeting the requires-python
            best_match = self.get_best_matching_cpython_version()
            if best_match is None:
                return
            python_spec = str(best_match)
        else:
            try:
                if python_spec not in self.python_requires:
                    return
            except InvalidVersion:
                return
        try:
            # otherwise if no interpreter is found, try to install it
            installed = InstallCommand.install_python(self, python_spec)
        except Exception as e:
            self.core.ui.error(f"Failed to install Python {python_spec}: {e}")
            return
        else:
            if filter_func is None or filter_func(installed):
                yield installed

    def find_interpreters(
        self, python_spec: str | None = None, search_venv: bool | None = None
    ) -> Iterable[PythonInfo]:
        """Return an iterable of interpreter paths that matches the given specifier,
        which can be:
            1. a version specifier like 3.7
            2. an absolute path
            3. a short name like python3
            4. None that returns all possible interpreters
        """
        config = self.config
        python: str | Path | None = None
        finder_arg: str | None = None

        if not python_spec:
            if config.get("python.use_pyenv", True) and os.path.exists(PYENV_ROOT):
                pyenv_shim = os.path.join(PYENV_ROOT, "shims", "python3")
                if os.name == "nt":
                    pyenv_shim += ".bat"
                if os.path.exists(pyenv_shim):
                    yield PythonInfo.from_path(pyenv_shim)
                elif os.path.exists(pyenv_shim.replace("python3", "python")):
                    yield PythonInfo.from_path(pyenv_shim.replace("python3", "python"))
            python = shutil.which("python") or shutil.which("python3")
            if python:
                yield PythonInfo.from_path(python)
        else:
            if not all(c.isdigit() for c in python_spec.split(".")):
                path = Path(python_spec)
                if path.exists():
                    python = find_python_in_path(python_spec)
                    if python:
                        yield PythonInfo.from_path(python)
                        return
                if len(path.parts) == 1:  # only check for spec with only one part
                    python = shutil.which(python_spec)
                    if python:
                        yield PythonInfo.from_path(python)
                        return
            finder_arg = python_spec
        if search_venv is None:
            search_venv = cast(bool, config["python.use_venv"])
        finder = self._get_python_finder(search_venv)
        for entry in finder.find_all(finder_arg, allow_prereleases=True):
            yield PythonInfo(entry)
        if not python_spec:
            # Lastly, return the host Python as well
            this_python = getattr(sys, "_base_executable", sys.executable)
            yield PythonInfo.from_path(this_python)

    def _get_python_finder(self, search_venv: bool = True) -> Finder:
        from findpython import Finder

        from pdm.cli.commands.venv.utils import VenvProvider

        providers: list[str] = self.config["python.providers"]
        venv_pos = -1
        if not providers:
            venv_pos = 0
        elif "venv" in providers:
            venv_pos = providers.index("venv")
            providers.remove("venv")
        old_rye_root = os.getenv("RYE_PY_ROOT")
        os.environ["RYE_PY_ROOT"] = os.path.expanduser(self.config["python.install_root"])
        try:
            finder = Finder(resolve_symlinks=True, selected_providers=providers or None)
        finally:
            if old_rye_root:  # pragma: no cover
                os.environ["RYE_PY_ROOT"] = old_rye_root
            else:
                del os.environ["RYE_PY_ROOT"]
        if search_venv and venv_pos >= 0:
            finder.add_provider(VenvProvider(self), venv_pos)
        return finder

    @property
    def is_distribution(self) -> bool:
        if not self.name:
            return False
        settings = self.pyproject.settings
        return cast(bool, settings.get("distribution", True))

    def get_setting(self, key: str) -> Any:
        """
        Get a setting from its dotted key (without the `tool.pdm` prefix).

        Returns `None` if the key does not exists.
        """
        try:
            return reduce(operator.getitem, key.split("."), self.pyproject.settings)
        except KeyError:
            return None

    def env_or_setting(self, var: str, key: str) -> Any:
        """
        Get a value from environment variable and fallback on a given setting.

        Returns `None` if both the environment variable and the key does not exists.
        """
        return os.getenv(var.upper()) or self.get_setting(key)

    def get_best_matching_cpython_version(
        self, use_minimum: bool | None = False, freethreaded: bool = False
    ) -> PythonVersion | None:
        """
        Returns the best matching CPython version that fits requires-python, this platform and arch.
        If no best match could be found, return None.

        Default for best match strategy is "highest" possible interpreter version. If "minimum" shall be used,
        set `use_minimum` to True.
        """

        def get_version(version: PythonVersion) -> str:
            return f"{version.major}.{version.minor}.{version.micro}"

        all_matches = get_all_installable_python_versions(build_dir=False)
        filtered_matches = [
            v
            for v in all_matches
            if v.freethreaded == freethreaded
            and get_version(v) in self.python_requires
            and v.implementation.lower() == "cpython"
        ]
        if filtered_matches:
            if use_minimum:
                return min(filtered_matches, key=lambda v: (v.major, v.minor, v.micro))
            return max(filtered_matches, key=lambda v: (v.major, v.minor, v.micro))

        return None

    @property
    def lock_targets(self) -> list[EnvSpec]:
        """Return the target environments for locking."""
        targets_config = self.pyproject.settings.get("lock", {}).get("targets")
        if not targets_config:
            return [self.environment.allow_all_spec]

        if not isinstance(targets_config, list):
            raise PdmUsageError("`tool.pdm.lock.targets` in pyproject.toml must be an array of tables")
        targets: list[EnvSpec] = []
        seen: set[EnvSpec] = set()
        for i, target in enumerate(targets_config):
            if not isinstance(target, dict):
                raise PdmUsageError(
                    f"Invalid lock target at index {i} in pyproject.toml: expected a table, got {target!r}"
                )
            try:
                replace_dict: dict[str, Any] = {}
                if requires_python := target.get("requires-python"):
                    replace_dict["requires_python"] = PySpecSet(requires_python)
                if platform := target.get("platform"):
                    replace_dict["platform"] = platform
                if implementation := target.get("implementation"):
                    replace_dict["implementation"] = implementation
                env_spec = self.environment.allow_all_spec.replace(**replace_dict)
                if target.get("gil-disabled") and env_spec.implementation is not None:
                    env_spec = dataclasses.replace(
                        env_spec,
                        implementation=Implementation.parse(env_spec.implementation.name, gil_disabled=True),
                    )
            except (PlatformError, ValueError) as e:
                raise PdmUsageError(f"Invalid lock target at index {i} in pyproject.toml: {e}") from e
            if env_spec not in seen:
                seen.add(env_spec)
                targets.append(env_spec)
        return targets

    def get_resolver(self, allow_uv: bool = True) -> type[Resolver]:
        """Get the resolver class to use for the project."""
        from pdm.resolver.resolvelib import RLResolver
        from pdm.resolver.uv import UvResolver

        if allow_uv and self.config.get("use_uv"):
            return UvResolver
        else:
            return RLResolver

    def get_synchronizer(self, quiet: bool = False, allow_uv: bool = True) -> type[BaseSynchronizer]:
        """Get the synchronizer class to use for the project."""
        from pdm.installers import BaseSynchronizer, Synchronizer, UvSynchronizer
        from pdm.installers.uv import QuietUvSynchronizer

        if allow_uv and self.config.get("use_uv"):
            return QuietUvSynchronizer if quiet else UvSynchronizer
        if quiet:
            return BaseSynchronizer
        return Synchronizer
