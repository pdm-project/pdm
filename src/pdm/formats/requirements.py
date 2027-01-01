from __future__ import annotations

import argparse
import hashlib
import posixpath
import re
import shlex
import urllib.parse
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from pdm.environments import BareEnvironment
from pdm.exceptions import PdmException, PdmUsageError
from pdm.formats.base import make_array
from pdm.models.requirements import FileRequirement, Requirement, check_dependency_url, parse_requirement

if TYPE_CHECKING:
    from argparse import Namespace
    from os import PathLike

    from pdm.models.candidates import Candidate
    from pdm.models.session import PDMPyPIClient
    from pdm.project import Project


#: A comment starts at a ``#`` that is either at the beginning of the line or
#: preceded by whitespace, matching pip's own ``COMMENT_RE``. Note that any
#: whitespace counts, not just a plain space: a tab before the ``#`` is common
#: in hand-written requirements files.
_COMMENT_RE = re.compile(r"(^|\s+)#.*$")


def _requirement_before_options(line: str) -> str:
    """Drop unquoted `` -`` options; keep quoted paths that contain `` - ``."""
    in_single = in_double = False
    for i, ch in enumerate(line):
        can_open = i == 0 or line[i - 1].isspace() or line[i - 1] in "=(<>;,"
        if ch == "'" and not in_double and (in_single or can_open):
            in_single = not in_single
        elif ch == '"' and not in_single and (in_double or can_open):
            in_double = not in_double
        elif not in_single and not in_double and ch.isspace() and line.startswith("-", i + 1):
            return line[:i].strip()
    return line.strip()


class RequirementParser:
    """Reference:
    https://pip.pypa.io/en/stable/reference/requirements-file-format/
    """

    # TODO: support no_binary, only_binary, prefer_binary, pre and no_index

    def __init__(self, session: PDMPyPIClient) -> None:
        self.requirements: list[Requirement] = []
        self.index_url: str | None = None
        self.extra_index_urls: list[str] = []
        self.no_index: bool = False
        self.find_links: list[str] = []
        self.trusted_hosts: list[str] = []
        parser = argparse.ArgumentParser()
        parser.add_argument("--index-url", "-i")
        parser.add_argument("--no-index", action="store_true")
        parser.add_argument("--extra-index-url", action="append")
        parser.add_argument("--find-links", "-f", action="append")
        parser.add_argument("--trusted-host", action="append")
        parser.add_argument("-e", "--editable", nargs="+")
        parser.add_argument("-r", "--requirement")
        self._parser = parser
        self._session = session

    def _clean_line(self, line: str) -> str:
        """Strip the surrounding whitespaces and comment from the line"""
        return _COMMENT_RE.sub("", line.strip()).strip()

    def _parse_line(self, filename: str, line: str) -> None:
        if not line.startswith("-"):
            # Starts with a requirement, just ignore all per-requirement options
            req_string = _requirement_before_options(line)
            quote = req_string[:1]
            req: Requirement
            if quote in {'"', "'"} and req_string.endswith(quote) and len(req_string) > 1:
                req = FileRequirement.create(path=req_string[1:-1])
            else:
                req = parse_requirement(req_string)
            if not req.name:
                assert isinstance(req, FileRequirement)
                req.name = req.guess_name()
            self.requirements.append(req)
            return
        args, _ = self._parser.parse_known_args(shlex.split(line))
        if args.index_url:
            self.index_url = args.index_url
        if args.no_index:
            self.no_index = args.no_index
        if args.extra_index_url:
            self.extra_index_urls.extend(args.extra_index_url)
        if args.find_links:
            self.find_links.extend(args.find_links)
        if args.trusted_host:
            self.trusted_hosts.extend(args.trusted_host)
        if args.editable:
            self.requirements.append(parse_requirement(" ".join(args.editable), True))
        if args.requirement:
            reference = urllib.parse.urlparse(args.requirement)
            source = urllib.parse.urlparse(filename)
            if reference.scheme in ("http", "https", "file"):
                referenced_requirements = args.requirement
            elif source.scheme in ("http", "https", "file"):
                referenced_requirements = urllib.parse.urljoin(filename, args.requirement)
            else:
                referenced_requirements = Path(filename).parent.joinpath(args.requirement).as_posix()
            self.parse_file(referenced_requirements)

    def parse_lines(self, lines: Iterable[str], filename: str = "<temp file>") -> None:
        this_line = ""
        for line in map(str.strip, lines):
            # Like pip, join the lines before removing the comments, and let a blank
            # line or a comment line end the requirement.
            is_comment = line.startswith("#")
            if line.endswith("\\") and not is_comment:
                this_line += line[:-1].rstrip() + " "
                continue
            self._parse_joined_line(filename, this_line + line)
            this_line = ""
        self._parse_joined_line(filename, this_line)

    def _parse_joined_line(self, filename: str, line: str) -> None:
        if line := self._clean_line(line):
            self._parse_line(filename, line)

    def parse_file(self, filename_or_url: str) -> None:
        parsed = urllib.parse.urlparse(filename_or_url)
        if parsed.scheme in ("http", "https", "file"):
            resp = self._session.get(filename_or_url)
            if resp.is_error:  # pragma: no cover
                raise PdmException(
                    f"Failed to fetch {filename_or_url}: ({resp.status_code} - {resp.reason_phrase}) {resp.text}"
                )
            return self.parse_lines(resp.text.splitlines(), filename_or_url)
        # pip accepts a requirements file that starts with a UTF-8 BOM, e.g. one saved by Notepad.
        with open(filename_or_url, encoding="utf-8-sig") as f:
            self.parse_lines(f, filename_or_url)


def check_fingerprint(project: Project, filename: PathLike) -> bool:
    from pdm.compat import tomllib

    with open(filename, "rb") as fp:
        try:
            tomllib.load(fp)
        except ValueError:
            # the file should be a requirements.txt
            # if it's not a TOML document nor py script.
            return Path(filename).suffix not in (".py", ".cfg")
        else:
            return False


def _split_host_port(netloc: str) -> tuple[str, int | None]:
    """Split a ``host[:port]`` string into a lowercased host and an optional port.

    ``urlsplit`` is used so that a bracketed IPv6 literal such as ``[::1]:8443``
    is split on the right colon. An unparsable port is reported as absent rather
    than raising, so a malformed value can never abort the import.
    """
    parsed = urllib.parse.urlsplit(f"//{netloc}")
    try:
        port = parsed.port
    except ValueError:  # pragma: no cover - malformed port, e.g. `host:abc`
        port = None
    return (parsed.hostname or "").lower(), port


def _is_url_trusted(url: str, trusted_hosts: list[str]) -> bool:
    """Check whether *url* is covered by one of pip's ``--trusted-host`` values.

    Matching is done on host and port only. The userinfo part of the URL is not
    compared, so credentials embedded in an index URL don't defeat the match, and
    a trusted host given without a port matches the URL whatever its port is,
    which is how pip treats it.
    """
    host, port = _split_host_port(urllib.parse.urlparse(url).netloc)

    for trusted in trusted_hosts:
        trusted_host, trusted_port = _split_host_port(trusted)
        if trusted_host == host and trusted_port in (None, port):
            return True
    return False


def convert_url_to_source(url: str, name: str | None, trusted_hosts: list[str], type: str = "index") -> dict[str, Any]:
    if not name:
        name = hashlib.sha1(url.encode("utf-8")).hexdigest()[:6]
    source = {
        "name": name,
        "url": url,
        "verify_ssl": not _is_url_trusted(url, trusted_hosts),
    }
    if type != "index":
        source["type"] = type
    return source


def convert(project: Project, filename: PathLike, options: Namespace) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    env = BareEnvironment(project)
    parser = RequirementParser(env.session)
    parser.parse_file(str(filename))
    backend = project.backend

    deps = make_array([], True)
    dev_deps = make_array([], True)

    for req in parser.requirements:
        if req.is_file_or_url:
            req.relocate(backend)  # type: ignore[attr-defined]
        if req.editable or options.dev:
            dev_deps.append(req.as_line())
        else:
            deps.append(req.as_line())
    data: dict[str, Any] = {}
    settings: dict[str, Any] = {}
    if dev_deps:
        dev_group = options.group if options.group and options.dev else "dev"
        settings["dev-dependencies"] = {dev_group: dev_deps}
    if options.group and deps:
        data["optional-dependencies"] = {options.group: deps}
    else:
        data["dependencies"] = deps
    sources: list[dict[str, Any]] = []
    if parser.index_url and not parser.no_index:
        sources.append(convert_url_to_source(parser.index_url, "pypi", parser.trusted_hosts))
    if not parser.no_index:
        for url in parser.extra_index_urls:
            sources.append(convert_url_to_source(url, None, parser.trusted_hosts))
    if parser.find_links:
        first, *find_links = parser.find_links
        sources.append(
            convert_url_to_source(
                first,
                "pypi" if parser.no_index else None,
                parser.trusted_hosts,
                "find_links",
            )
        )
        for url in find_links:
            sources.append(convert_url_to_source(url, None, parser.trusted_hosts, "find_links"))

    if sources:
        settings["source"] = sources
    return data, settings


def _prefix_export_path(path: str) -> str:
    """Keep absolute and parent-relative paths, and mark other relative paths with ``./``."""
    if path.startswith(("/", "../")) or (len(path) >= 2 and path[1] == ":"):
        return path
    if path == "." or path.startswith("./"):
        return path
    return "./" + path


def _editable_local_requirement_line(req: FileRequirement) -> str | None:
    """``-e`` line for a local editable directory, or None to use ``as_line()``.

    Local editables without a subdirectory are already a relative path, with
    extras on the path. A subdirectory is joined onto that same path. pip 26
    installs ``file://...#egg=name&subdirectory=...`` and rejects
    ``#egg=name[extra]`` as an invalid egg fragment, so extras stay off the
    fragment.
    """
    if req.is_vcs or not req.editable or not req.str_path:
        return None
    path = req.str_path
    if req.subdirectory:
        path = posixpath.normpath(posixpath.join(path, req.subdirectory.replace("\\", "/")))
        path = _prefix_export_path(path)
    extras = f"[{','.join(sorted(req.extras))}]" if req.extras else ""
    target = f"{path}{extras}"
    if any(ch.isspace() or ch in ("'", '"') for ch in target):
        target = shlex.quote(target)
    marker = f" {req._format_marker()}" if req.marker else ""
    return f"-e {target}{marker}"


def export(
    project: Project,
    candidates: list[Candidate] | list[Requirement],
    options: Namespace,
) -> str:
    from pdm.models.candidates import Candidate

    lines = ["# This file is @generated by PDM.\n# Please do not edit it manually.\n\n"]
    collected_req: set[str] = set()
    for candidate in sorted(candidates, key=lambda x: x.identify()):  # type: ignore[attr-defined]
        if isinstance(candidate, Candidate):
            req = candidate.req.as_pinned_version(candidate.version)
            if options.hashes and not candidate.hashes:
                raise PdmUsageError(f"Hash is not available for '{req}', please export with `--no-hashes` option.")
        else:
            assert isinstance(candidate, Requirement)
            req = candidate
        line = _editable_local_requirement_line(req) if isinstance(req, FileRequirement) else None
        if line is None:
            line = req.as_line()
        if isinstance(req, FileRequirement) and (url := req.get_full_url()):
            check_dependency_url(url, project)
            line = line.replace(url, project.backend.expand_line(url, options.expandvars), 1)
        if line in collected_req:
            continue
        lines.append(line)
        collected_req.add(line)
        if options.hashes and getattr(candidate, "hashes", None):
            for item in sorted({row["hash"] for row in candidate.hashes}):  # type: ignore[union-attr]
                lines.append(f" \\\n    --hash={item}")
        lines.append("\n")
    if (options.self or options.editable_self) and not project.is_distribution:
        raise PdmUsageError("Cannot export the project itself in a non-library project.")
    if options.hashes and (options.self or options.editable_self):
        raise PdmUsageError("Hash is not available for `--self/--editable-self`. Please export with `--no-hashes`.")
    if options.self:
        lines.append(".  # this package\n")
    elif options.editable_self:
        lines.append("-e .  # this package\n")

    for source in project.get_sources(expand_env=options.expandvars, include_stored=False):
        url = cast(str, source.url)
        source_type = source.type or "index"
        match source_type:
            case "index":
                prefix = "--index-url" if source.name == "pypi" else "--extra-index-url"
            case "find_links":
                prefix = "--find-links"
            case _:
                raise ValueError(f"Unknown source type: {source_type}")
        lines.append(f"{prefix} {url}\n")
        if source.verify_ssl is False:
            # Keep the port: `--trusted-host example.org` does not cover
            # `https://example.org:8443/simple` for pip.
            host, port = _split_host_port(urllib.parse.urlparse(url).netloc)
            if ":" in host:  # an IPv6 literal has to stay bracketed
                host = f"[{host}]"
            lines.append(f"--trusted-host {host}{f':{port}' if port else ''}\n")
    return "".join(lines)
