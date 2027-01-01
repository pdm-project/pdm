from __future__ import annotations

import contextlib
import json
import os
import stat
import threading
import warnings
from collections.abc import Iterator
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from installer import install as _install
from installer._core import _process_WHEEL_file
from installer.destinations import SchemeDictionaryDestination
from installer.exceptions import InvalidWheelSource
from installer.records import RecordEntry, parse_record_file
from installer.sources import WheelContentElement, WheelSource
from installer.sources import WheelFile as _WheelFile

from pdm.exceptions import PDMWarning
from pdm.models.cached_package import CachedPackage
from pdm.utils import make_file_executable

_WINDOWS = os.name == "nt"

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any, BinaryIO, Literal

    from installer.sources import WheelContentElement
    from installer.utils import Scheme

    from pdm.environments import BaseEnvironment
    from pdm.termui import UI

    LinkMethod = Literal["symlink", "hardlink", "copy"]


class WheelFile(_WheelFile):
    @cached_property
    def dist_info_dir(self) -> str:
        namelist = self._zipfile.namelist()
        try:
            return next(name.split("/")[0] for name in namelist if name.split("/")[0].endswith(".dist-info"))
        except StopIteration:  # pragma: no cover
            canonical_name = super().dist_info_dir
            raise InvalidWheelSource(f"The wheel doesn't contain metadata {canonical_name!r}") from None


class PackageWheelSource(WheelSource):
    def __init__(self, package: CachedPackage) -> None:
        self.package = package

        distribution, version = package.path.name.split("-")[:2]
        super().__init__(distribution, version)

    @property
    def dist_info_dir(self) -> str:
        return self.package.dist_info.name

    @property
    def dist_info_filenames(self) -> list[str]:
        return os.listdir(self.package.dist_info)

    def read_dist_info(self, filename: str) -> str:
        return self.package.dist_info.joinpath(filename).read_text("utf-8")

    def iter_files(self) -> Iterable[Path]:
        for root, _, files in os.walk(self.package.path):
            for file in files:
                if Path(root) == self.package.path and file in CachedPackage.cache_files:
                    continue
                yield Path(root, file)

    def get_contents(self) -> Iterator[WheelContentElement]:
        record_lines = self.read_dist_info("RECORD").splitlines()
        records = parse_record_file(record_lines)
        record_mapping = {record[0]: record for record in records}

        for item in self.iter_files():
            fn = item.relative_to(self.package.path).as_posix()

            # Pop record with empty default, because validation is handled by `validate_record`
            record = record_mapping.pop(fn, (fn, "", ""))

            # Borrowed from:
            # https://github.com/pypa/pip/blob/0f21fb92/src/pip/_internal/utils/unpacking.py#L96-L100
            mode = item.stat().st_mode
            is_executable = bool(mode and stat.S_ISREG(mode) and mode & 0o111)

            with item.open("rb") as stream:
                yield record, stream, is_executable


def _path_key(base: str, path: str) -> str:
    """Filesystem key of ``path`` installed relative to ``base``.

    Absolute and normalized so the same file matches no matter which scheme it
    is recorded under: a RECORD entry for a script is relative to the library
    root (e.g. ``../../../bin/tool``) while the file is written relative to the
    scripts scheme.
    """
    return os.path.normcase(os.path.abspath(os.path.join(base, path)))


class _FileOwnership:
    """Which distributions provide which installed files (issue #3651).

    One instance is shared by all installations into the same environment. A
    distribution claims a path as soon as it starts writing it, so a parallel
    install can see an owner whose RECORD file is not written yet.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._claimants: dict[str, set[str]] = {}
        self._scanned = False

    def load(self, roots: Iterable[str]) -> None:
        """Index the installed RECORD files below ``roots``, once."""
        with self._lock:
            if self._scanned:
                return
            self._scanned = True
            for root in roots:
                base = Path(root)
                if not base.is_dir():
                    continue
                for dist_info in base.glob("*.dist-info"):
                    record = dist_info / "RECORD"
                    if not record.is_file():
                        continue
                    dist = dist_info.name[: -len(".dist-info")].rsplit("-", 1)[0]
                    with contextlib.suppress(Exception):  # ignore malformed RECORD files
                        rows = parse_record_file(record.read_text("utf-8", errors="ignore").splitlines())
                        for entry, _hash, _size in rows:
                            self._claimants.setdefault(_path_key(root, entry), set()).add(dist)

    def claim(self, key: str, dist: str) -> None:
        with self._lock:
            self._claimants.setdefault(key, set()).add(dist)

    def claimants(self, key: str) -> set[str]:
        with self._lock:
            return set(self._claimants.get(key, ()))


_ownership_indices: WeakKeyDictionary[BaseEnvironment, _FileOwnership] = WeakKeyDictionary()
_ownership_indices_lock = threading.Lock()


def _ownership_for(environment: BaseEnvironment) -> _FileOwnership:
    """Return the ownership index shared by all installs into ``environment``."""
    with _ownership_indices_lock:
        index = _ownership_indices.get(environment)
        if index is None:
            index = _FileOwnership()
            _ownership_indices[environment] = index
        return index


class InstallDestination(SchemeDictionaryDestination):
    def __init__(
        self,
        *args: Any,
        link_method: LinkMethod = "copy",
        rename_pth: bool = False,
        dist_name: str | None = None,
        ownership: _FileOwnership | None = None,
        ui: UI | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.link_method = link_method
        self.rename_pth = rename_pth
        self.dist_name = dist_name
        self.ui = ui
        # Replaced paths -> the other distributions that owned them (issue #3651).
        self.overwritten_files: dict[str, list[str]] = {}
        self._ownership = ownership if ownership is not None else _FileOwnership()
        self._ownership.load(self.scheme_dict.values())

    def _owner_from_cache_link(self, target_path: Path) -> str | None:
        """Name the distribution a cached symlink points at, if any."""
        if not target_path.is_symlink():
            return None
        for part in Path(os.readlink(target_path)).parts:
            if part.endswith(".whl.cache"):
                return part[: -len(".whl.cache")].split("-")[0]
        return None

    def _previous_owners(self, scheme: Scheme, path: str, target_path: Path) -> list[str]:
        """Names of the *other* distributions providing ``path``, if any."""
        from packaging.utils import canonicalize_name

        if self.dist_name is None:
            return []
        owner = self._owner_from_cache_link(target_path)
        if owner is not None:
            # A cached symlink points at one distribution's wheel: that is the
            # distribution whose content is actually being replaced.
            claimants = {owner}
        else:
            claimants = self._ownership.claimants(_path_key(self.scheme_dict[scheme], path))
        me = canonicalize_name(self.dist_name)
        others = {canonicalize_name(name) for name in claimants}
        others.discard(me)
        return sorted(others)

    def _warn_overwritten_files(self) -> None:
        if not self.overwritten_files or self.dist_name is None:
            return
        from packaging.utils import canonicalize_name

        owners = sorted({owner for others in self.overwritten_files.values() for owner in others})
        files = sorted(self.overwritten_files)
        shown = ", ".join(files[:10])
        if len(files) > 10:
            shown += f", and {len(files) - 10} more"
        message = (
            f"{canonicalize_name(self.dist_name)} overwrites {len(files)} file(s) already provided by "
            f"{', '.join(owners)}: {shown}. "
            "When several distributions provide the same file, only the last installed one takes effect."
        )
        if self.ui is not None:
            self.ui.warn(message)
        else:
            warnings.warn(message, PDMWarning, stacklevel=1)

    def _compile_bytecode(self, scheme: Scheme, record: RecordEntry) -> None:
        if self.link_method == "symlink":
            return
        super()._compile_bytecode(scheme, record)

    def finalize_installation(
        self,
        scheme: Scheme,
        record_file_path: str,
        records: Iterable[tuple[Scheme, RecordEntry]],
    ) -> None:
        if not _WINDOWS:
            try:
                return super().finalize_installation(scheme, record_file_path, records)
            finally:
                self._warn_overwritten_files()

        from installer.destinations import construct_record_file

        def prefix_for_scheme(file_scheme: Scheme) -> str | None:
            if file_scheme == scheme:
                return None
            try:
                path = os.path.relpath(self.scheme_dict[file_scheme], start=self.scheme_dict[scheme])
            except ValueError:
                path = os.path.abspath(self.scheme_dict[file_scheme])
            return path + "/"

        record_list = list(records)
        with construct_record_file(record_list, prefix_for_scheme) as record_stream:
            self.write_to_fs(scheme, record_file_path, record_stream, is_executable=False)

        for file_scheme, record in record_list:
            self._compile_bytecode(file_scheme, record)

        self._warn_overwritten_files()

    def write_to_fs(self, scheme: Scheme, path: str, stream: BinaryIO, is_executable: bool) -> RecordEntry:
        from installer.records import Hash
        from installer.utils import copyfileobj_with_hashing

        target_path = self._path_with_destdir(scheme, path)
        if self.dist_name is not None:
            # Claim the path before writing it, so a concurrent install that
            # overwrites it sees us even before our RECORD file exists.
            self._ownership.claim(_path_key(self.scheme_dict[scheme], path), self.dist_name)
        staged_pth = self.rename_pth and target_path.name.endswith(".pth") and "/" not in path
        # A staged .pth write lands in `<name>.pdmtmp` while the final file may
        # not exist yet, so the overwrite probe must check the staged target too.
        candidates = [target_path]
        if staged_pth:
            candidates.append(target_path.with_name(target_path.name + ".pdmtmp"))
        owners: set[str] = set()
        for existing in candidates:
            if not existing.exists():
                continue
            owners.update(self._previous_owners(scheme, path, existing))
            existing.unlink()
        if owners:
            self.overwritten_files[path] = sorted(owners)

        target_path.parent.mkdir(parents=True, exist_ok=True)

        if staged_pth:
            # Postpone the creation of pth files since it may cause race condition
            # when multiple packages are installed at the same time.
            target_path = target_path.with_name(target_path.name + ".pdmtmp")
        if self.link_method == "copy" or not hasattr(stream, "name"):
            with open(target_path, "wb") as f:
                hash_, size = copyfileobj_with_hashing(stream, f, self.hash_algorithm)
        else:
            src_path = stream.name
            # create links, we don't need the stream anymore
            stream.close()
            if self.link_method == "symlink":
                os.symlink(src_path, target_path)
            else:  # hardlink
                os.link(src_path, target_path)
            hash_ = ""
            size = os.path.getsize(target_path)

        if is_executable:
            make_file_executable(target_path)
        return RecordEntry(path, Hash(self.hash_algorithm, hash_), size)


def _get_link_method(cache_method: str) -> LinkMethod:
    from pdm import utils

    if "symlink" in cache_method and utils.fs_supports_link_method("symlink"):
        return "symlink"

    if "link" in cache_method and utils.fs_supports_link_method("link"):
        return "hardlink"
    return "copy"


def install_wheel(
    wheel: Path,
    environment: BaseEnvironment,
    direct_url: dict[str, Any] | None = None,
    install_links: bool = False,
    rename_pth: bool = False,
    requested: bool = False,
) -> str:
    """Only create .pth files referring to the cached package.
    If the cache doesn't exist, create one.
    """
    interpreter = str(environment.interpreter.executable)
    script_kind = environment.script_kind
    # the cache_method can be any of "symlink", "hardlink", "copy" and "pth"
    cache_method: str = environment.project.config["install.cache_method"]
    dist_name = wheel.name.split("-")[0]
    link_method: LinkMethod | None
    if not install_links or dist_name == "editables":
        link_method = "copy"
    else:
        link_method = _get_link_method(cache_method)

    additional_metadata: dict[str, bytes] = {"INSTALLER": b"pdm"}
    if direct_url is not None:
        additional_metadata["direct_url.json"] = json.dumps(direct_url, indent=2).encode()
    if requested:
        additional_metadata["REQUESTED"] = b""

    destination = InstallDestination(
        scheme_dict=environment.get_paths(dist_name),
        interpreter=interpreter,
        script_kind=script_kind,
        link_method=link_method,
        rename_pth=rename_pth,
        dist_name=dist_name,
        ownership=_ownership_for(environment),
        ui=environment.project.core.ui,
    )
    if install_links:
        package = environment.project.package_cache.cache_wheel(wheel)
        source = PackageWheelSource(package)
        if link_method == "symlink":
            # Track usage when symlink is used
            additional_metadata["REFER_TO"] = package.path.as_posix().encode()
        dist_info_dir = install(source, destination=destination, additional_metadata=additional_metadata)
        if link_method == "symlink":
            package.add_referrer(dist_info_dir)
    else:
        with WheelFile.open(wheel) as source:
            dist_info_dir = install(source, destination=destination, additional_metadata=additional_metadata)
    return dist_info_dir


def install(
    source: WheelSource, destination: SchemeDictionaryDestination, additional_metadata: dict[str, bytes] | None = None
) -> str:
    """A lower level installation method that is copied from installer
    but is controlled by extra parameters.

    Return the .dist-info path
    """
    _install(source, destination, additional_metadata=additional_metadata or {})
    root_scheme = _process_WHEEL_file(source)
    return os.path.join(destination.scheme_dict[root_scheme], source.dist_info_dir)
