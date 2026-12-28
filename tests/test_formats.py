import hashlib
import shutil
from argparse import Namespace
from textwrap import dedent
from urllib.parse import quote

import pytest
import tomlkit

from pdm.compat import tomllib
from pdm.exceptions import PdmUsageError
from pdm.formats import MetaConvertError, flit, pipfile, poetry, requirements, setup_py
from pdm.formats.uv import uv_file_builder
from pdm.models.repositories import LockedRepository
from pdm.models.requirements import parse_requirement
from pdm.utils import cd
from tests import FIXTURES


def ns(**kwargs):
    default_options = {
        "dev": False,
        "group": None,
        "expandvars": False,
        "self": False,
        "editable_self": False,
        "hashes": True,
    }
    kwargs = {**default_options, **kwargs}
    self = kwargs.pop("self")
    rv = Namespace(**kwargs)
    rv.self = self
    return rv


def test_convert_pipfile(project):
    golden_file = FIXTURES / "Pipfile"
    assert pipfile.check_fingerprint(project, golden_file)
    result, settings = pipfile.convert(project, golden_file, None)

    assert settings["resolution"]["allow-prereleases"]
    assert result["requires-python"] == ">=3.6"

    assert not settings.get("dev-dependencies", {}).get("dev")

    assert "requests" in result["dependencies"]
    assert 'pywinusb; sys_platform == "win32"' in result["dependencies"]

    assert settings["source"][0]["url"] == "https://pypi.python.org/simple"


def test_convert_pipfile_custom_categories(project):
    pipfile_path = project.root / "Pipfile"
    pipfile_path.write_text(
        '[packages]\nrequests = "*"\n\n'
        '[dev-packages]\npytest = "*"\n\n'
        '[docs]\nsphinx = ">=7"\n\n'
        '[scripts]\nserve = "python -m http.server"\n',
        encoding="utf-8",
    )
    result, settings = pipfile.convert(project, pipfile_path, None)

    assert result["dependencies"] == ["requests"]
    assert settings["dev-dependencies"] == {"dev": ["pytest"], "docs": ["sphinx>=7"]}


def test_convert_pipfile_file_url(project):
    pipfile_path = project.root / "Pipfile"
    pipfile_path.write_text(
        '[packages]\nmy-package = {file = "https://example.com/packages/my-package-1.0.tar.gz"}\n',
        encoding="utf-8",
    )
    result, _ = pipfile.convert(project, pipfile_path, None)

    assert result["dependencies"] == ["my-package @ https://example.com/packages/my-package-1.0.tar.gz"]


def test_convert_pipfile_relative_path(project):
    pipfile_dir = project.root / "legacy"
    package = pipfile_dir / "my-lib"
    package.mkdir(parents=True)
    package.joinpath("pyproject.toml").write_text('[project]\nname = "my-lib"\nversion = "1.0"\n')
    pipfile_path = pipfile_dir / "Pipfile"
    pipfile_path.write_text(
        '[packages]\nmy-lib = {path = "./my-lib"}\n\n[dev-packages]\nmy-lib = {path = "./my-lib", editable = true}\n',
        encoding="utf-8",
    )
    with cd(project.root):
        result, settings = pipfile.convert(project, pipfile_path, None)

    url = project.backend.relative_path_to_url("legacy/my-lib")
    assert result["dependencies"] == [f"my-lib @ {url}"]
    assert settings["dev-dependencies"]["dev"] == [f"-e {url}#egg=my-lib"]


@pytest.mark.parametrize(
    "entry,expected",
    [
        ('"2.31.0"', "requests==2.31.0"),
        ('{version = "2.31.0"}', "requests==2.31.0"),
        ('{version = "2.31.0", extras = ["socks"]}', "requests[socks]==2.31.0"),
        ('"2.*"', "requests==2.*"),
        ('"*"', "requests"),
        ('{version = "*"}', "requests"),
        ('"==2.31.0"', "requests==2.31.0"),
        ('">=2.31"', "requests>=2.31"),
        ('"~=2.31"', "requests~=2.31"),
    ],
)
def test_convert_pipfile_version_without_operator(project, entry, expected):
    """Pipenv treats a version without an operator as an exact pin."""
    pipfile_path = project.root / "Pipfile"
    pipfile_path.write_text(f"[packages]\nrequests = {entry}\n", encoding="utf-8")
    result, _ = pipfile.convert(project, pipfile_path, None)

    assert result["dependencies"] == [expected]


@pytest.mark.parametrize(
    "marker,expected",
    [
        ("== 'win32'", 'sys_platform == "win32"'),
        ("in 'linux darwin'", 'sys_platform in "linux darwin"'),
        ("not in 'linux darwin'", 'sys_platform not in "linux darwin"'),
    ],
)
def test_convert_pipfile_marker_key_operator(project, marker, expected):
    """A marker key needs a space before alphabetic operators such as `in`."""
    pipfile_path = project.root / "Pipfile"
    pipfile_path.write_text(
        f'[packages]\nuvloop = {{version = ">=0.21.0", sys_platform = "{marker}"}}\n',
        encoding="utf-8",
    )
    result, _ = pipfile.convert(project, pipfile_path, None)

    assert result["dependencies"] == [f"uvloop>=0.21.0; {expected}"]


@pytest.mark.parametrize(
    "requires",
    [
        "",  # an empty [requires] table
        'platform_system = "Linux"\n',  # only non-python markers
    ],
)
def test_convert_pipfile_requires_without_python(project, requires):
    """`[requires]` without a python key used to emit `requires-python = ">=None"`."""
    pipfile_path = project.root / "Pipfile"
    pipfile_path.write_text(f"[requires]\n{requires}", encoding="utf-8")
    result, _ = pipfile.convert(project, pipfile_path, None)

    assert "requires-python" not in result


@pytest.mark.parametrize("is_dev", [True, False])
def test_convert_requirements_file(project, is_dev):
    golden_file = FIXTURES / "requirements.txt"
    assert requirements.check_fingerprint(project, golden_file)
    options = ns(dev=is_dev)
    result, settings = requirements.convert(project, golden_file, options)
    group = settings["dev-dependencies"]["dev"] if is_dev else result["dependencies"]
    dev_group = settings["dev-dependencies"]["dev"]

    assert len(settings["source"]) == 2
    assert "webassets==2.0" in group
    assert 'whoosh==2.7.4; sys_platform == "win32"' in group
    assert "-e git+https://github.com/pypa/pip.git@main#egg=pip" in dev_group
    if not is_dev:
        assert "-e git+https://github.com/pypa/pip.git@main#egg=pip" not in group
    assert (
        "pep508-package @ git+https://github.com/techalchemy/test-project.git"
        "@master#subdirectory=parent_folder/pep508-package" in group
    )


@pytest.mark.parametrize(
    "line, expected",
    [
        ("requests==2.31.0\t# tab before comment", "requests==2.31.0"),
        ("requests==2.31.0 # space before comment", "requests==2.31.0"),
        ("requests==2.31.0\x0c# formfeed before comment", "requests==2.31.0"),
        ("requests==2.31.0   \t  # mixed whitespace", "requests==2.31.0"),
        ("# a whole-line comment", ""),
        ("   \t# an indented whole-line comment", ""),
        # A `#` not preceded by whitespace is part of the requirement, e.g. a URL fragment
        (
            "git+https://github.com/test-root/demo.git#egg=demo",
            "git+https://github.com/test-root/demo.git#egg=demo",
        ),
    ],
)
def test_requirements_clean_line_strips_comments(line, expected):
    parser = requirements.RequirementParser(None)
    assert parser._clean_line(line) == expected


@pytest.mark.parametrize("end", ["", "# via foo", "    # via foo", "# via foo \\"])
def test_requirements_continuation_ends_at_blank_or_comment_line(end):
    parser = requirements.RequirementParser(None)
    parser.parse_lines(["six==1.0 \\", "    --hash=sha256:abc \\", end, "idna==3.0"])
    assert [req.as_line() for req in parser.requirements] == ["six==1.0", "idna==3.0"]


def test_requirements_options_repeated_on_one_line():
    parser = requirements.RequirementParser(None)
    parser.parse_lines(
        [
            "--extra-index-url https://a.example/simple --extra-index-url https://b.example/simple",
            "--trusted-host a.example --trusted-host b.example",
            "-f https://a.example/links -f https://b.example/links",
        ]
    )
    assert parser.extra_index_urls == ["https://a.example/simple", "https://b.example/simple"]
    assert parser.trusted_hosts == ["a.example", "b.example"]
    assert parser.find_links == ["https://a.example/links", "https://b.example/links"]


def test_convert_requirements_file_with_tab_before_comment(project):
    req_file = project.root.joinpath("reqs.txt")
    req_file.write_text("webassets==2.0\t# a tab-separated comment\n", encoding="utf-8")
    result, _ = requirements.convert(project, str(req_file), ns())

    assert result["dependencies"] == ["webassets==2.0"]


@pytest.mark.parametrize(
    "content,expected",
    [
        ("webassets==2.0\nsix\n", ["webassets==2.0", "six"]),
        ("# pinned versions\nsix\n", ["six"]),
    ],
)
def test_convert_requirements_file_with_utf8_bom(project, content, expected):
    req_file = project.root.joinpath("reqs.txt")
    req_file.write_text(content, encoding="utf-8-sig")
    assert requirements.check_fingerprint(project, str(req_file))
    result, _ = requirements.convert(project, str(req_file), ns())

    assert result["dependencies"] == expected


@pytest.mark.parametrize(
    "line",
    ['"./foo - bar"', "'./foo - bar'", '"./foo - bar" --hash=sha256:abc'],
)
def test_requirements_quoted_path_with_space_dash_is_kept(line):
    parser = requirements.RequirementParser(None)
    parser._parse_line("reqs.txt", line)
    assert parser.requirements[0].str_path == "./foo - bar"


@pytest.mark.parametrize("path_kind", ["relative", "absolute"])
@pytest.mark.parametrize("suffix", ["", ' ; python_version < "3.9"', '[test]; python_version < "3.9"'])
def test_import_requirements_local_path_with_spaces(project, pdm, monkeypatch, path_kind, suffix):
    monkeypatch.chdir(project.root)
    package = project.root / "local pkg"
    package.mkdir()
    package.joinpath("pyproject.toml").write_text('[project]\nname = "local-pkg"\nversion = "1.0"\n')
    path = "./local pkg" if path_kind == "relative" else package.as_posix()
    req_file = project.root / "requirements.txt"
    req_file.write_text(f"{path}{suffix} --hash=sha256:abc\n", encoding="utf-8")

    pdm(["import", "-f", "requirements", str(req_file)], obj=project, strict=True)

    extras = "[test]" if suffix.startswith("[") else ""
    url = project.backend.relative_path_to_url("local pkg") if path_kind == "relative" else package.as_uri()
    marker = ' ; python_version < "3.9"' if suffix else ""
    assert project.pyproject.metadata["dependencies"] == [f"local-pkg{extras} @ {url}{marker}"]


def test_requirements_env_marker_quotes_are_kept():
    parser = requirements.RequirementParser(None)
    parser._parse_line("reqs.txt", 'whoosh==2.7.4; sys_platform == "win32"')
    assert parser.requirements[0].as_line() == 'whoosh==2.7.4; sys_platform == "win32"'


@pytest.mark.parametrize(
    "reference,expected_url",
    [
        ("child.txt", "https://example.com/base/child.txt"),
        ("../child.txt", "https://example.com/child.txt"),
        ("https://other.example/child.txt", "https://other.example/child.txt"),
    ],
)
def test_remote_requirements_resolve_nested_reference(mocker, reference, expected_url):
    session = mocker.Mock()
    session.get.side_effect = [
        mocker.Mock(is_error=False, text=f"-r {reference}"),
        mocker.Mock(is_error=False, text="webassets==2.0"),
    ]
    parser = requirements.RequirementParser(session)

    parser.parse_file("https://example.com/base/requirements.txt")

    assert [call.args[0] for call in session.get.call_args_list] == [
        "https://example.com/base/requirements.txt",
        expected_url,
    ]
    assert [req.as_line() for req in parser.requirements] == ["webassets==2.0"]


def test_convert_requirements_file_without_name(project, vcs):
    req_file = project.root.joinpath("reqs.txt")
    project.root.joinpath("reqs.txt").write_text("git+https://github.com/test-root/demo.git\n")
    assert requirements.check_fingerprint(project, str(req_file))
    result, _ = requirements.convert(project, str(req_file), ns())

    assert result["dependencies"] == ["demo @ git+https://github.com/test-root/demo.git"]


def test_build_uv_pyproject_toml_with_workspace(project):
    project.pyproject.settings["workspace"] = {"members": ["packages/*"]}
    project.pyproject.write()
    for name in ("foo", "bar"):
        member_path = project.root / "packages" / name
        member_path.mkdir(parents=True)
        member_path.joinpath("pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
    req = parse_requirement("foo>=0.1")
    req.groups = ["default"]
    locked_repo = LockedRepository({}, project.sources, project.environment)

    with uv_file_builder(project, ">=3.10", project.with_workspace_dependencies([req]), locked_repo) as builder:
        path = builder.build_pyproject_toml()
        with path.open("rb") as fp:
            data = tomllib.load(fp)

    assert data["project"]["requires-python"] == ">=3.10"
    assert set(data["project"]["dependencies"]) == {"foo>=0.1", "bar"}
    assert data["tool"]["uv"]["workspace"]["members"] == ["packages/*"]
    assert data["tool"]["uv"]["sources"]["foo"] == {"workspace": True}
    assert data["tool"]["uv"]["sources"]["bar"] == {"workspace": True}


def test_build_uv_files_when_files_cannot_be_renamed(project, monkeypatch):
    """The original files may not be renamable, e.g. when pyproject.toml is a
    bind mount in a container renaming it fails with EBUSY. The builder must
    fall back to restoring the content in place. See issue #3292.
    """
    import errno
    from pathlib import Path

    def busy_rename(self, target):
        raise OSError(errno.EBUSY, "Device or resource busy")

    pyproject_path = project.root / "pyproject.toml"
    original_pyproject = pyproject_path.read_bytes()
    uv_lock_path = project.root / "uv.lock"
    uv_lock_path.write_text('[metadata]\nname = "sentinel"\n', encoding="utf-8")
    original_uv_lock = uv_lock_path.read_bytes()

    locked_repo = LockedRepository({}, project.sources, project.environment)
    monkeypatch.setattr(Path, "rename", busy_rename)
    with uv_file_builder(project, ">=3.10", [], locked_repo) as builder:
        path = builder.build_pyproject_toml()
        with path.open("rb") as fp:
            data = tomllib.load(fp)
        assert data["project"]["requires-python"] == ">=3.10"
        lock_path = builder.build_uv_lock()
        with lock_path.open("rb") as fp:
            lock_data = tomllib.load(fp)
        assert lock_data["version"] == 1
    assert pyproject_path.read_bytes() == original_pyproject
    assert uv_lock_path.read_bytes() == original_uv_lock


@pytest.mark.parametrize("source_kind", ["path", "url", "vcs"])
def test_build_uv_pyproject_preserves_file_requirement_metadata(project, source_kind):
    wheel = FIXTURES / "artifacts" / "first-2.0.2-py2.py3-none-any.whl"
    source = {
        "path": wheel.as_uri(),
        "url": "https://example.invalid/first-2.0.2-py2.py3-none-any.whl",
        "vcs": "git+https://example.invalid/first.git@main",
    }[source_kind]
    req = parse_requirement(f'first[feature] @ {source} ; sys_platform == "linux"')
    original = req.as_line()
    req.groups = ["default", "tools"]
    locked_repo = LockedRepository({}, project.sources, project.environment)

    with uv_file_builder(project, ">=3.10", [req], locked_repo) as builder:
        path = builder.build_pyproject_toml()
        with path.open("rb") as fp:
            data = tomllib.load(fp)

    expected = 'first[feature]; sys_platform == "linux"'
    assert data["project"]["dependencies"] == [expected]
    assert data["project"]["optional-dependencies"]["tools"] == [expected]
    assert set(data["tool"]["uv"]["sources"]) == {"first"}
    assert req.as_line() == original


def test_build_uv_pyproject_preserves_workspace_file_metadata(project):
    member = project.root / "packages" / "foo"
    member.mkdir(parents=True)
    member.joinpath("pyproject.toml").write_text('[project]\nname = "foo"\nversion = "0.1.0"\n')
    project.pyproject.settings["workspace"] = {"members": ["packages/*"]}
    req = parse_requirement(f'foo[feature] @ {member.as_uri()} ; sys_platform == "linux"')
    req.groups = ["default"]
    locked_repo = LockedRepository({}, project.sources, project.environment)

    with uv_file_builder(project, ">=3.10", [req], locked_repo) as builder:
        path = builder.build_pyproject_toml()
        with path.open("rb") as fp:
            data = tomllib.load(fp)

    assert data["project"]["dependencies"] == ['foo[feature]; sys_platform == "linux"']
    assert data["tool"]["uv"]["sources"]["foo"] == {"workspace": True}


def test_build_uv_files_without_project_name_and_version(project):
    """uv requires project.name/version, so a placeholder is filled in for applications
    that declare neither. See issue #3421.
    """
    from pdm.formats.uv import PLACEHOLDER_NAME, PLACEHOLDER_VERSION

    del project.pyproject.metadata["name"]
    del project.pyproject.metadata["version"]
    project.pyproject.write()

    locked_repo = LockedRepository({}, project.sources, project.environment)
    with uv_file_builder(project, ">=3.10", [], locked_repo) as builder:
        pyproject_path = builder.build_pyproject_toml()
        with pyproject_path.open("rb") as fp:
            pyproject_data = tomllib.load(fp)
        lock_path = builder.build_uv_lock()
        with lock_path.open("rb") as fp:
            lock_data = tomllib.load(fp)

    # uv refuses to parse a pyproject.toml whose [project] table lacks either key
    assert pyproject_data["project"].get("name") == PLACEHOLDER_NAME
    assert pyproject_data["project"].get("version") == PLACEHOLDER_VERSION
    roots = [p for p in lock_data["package"] if p["name"] == PLACEHOLDER_NAME]
    assert len(roots) == 1
    assert roots[0]["version"] == PLACEHOLDER_VERSION
    assert roots[0]["source"] == {"virtual": "."}


def test_build_uv_lock_root_entry_groups_dependencies(project):
    """The root entry carries the requirements, split between `dependencies` and
    `optional-dependencies` by group. Covers the loop the placeholder fix de-indented."""
    from pdm.formats.uv import PLACEHOLDER_NAME
    from pdm.models.candidates import Candidate
    from pdm.models.repositories import Package

    del project.pyproject.metadata["name"]
    project.pyproject.write()

    locked_repo = LockedRepository({}, project.sources, project.environment)
    reqs = []
    for name, groups in [("first", ["default"]), ("second", ["tui"]), ("third", [])]:
        req = parse_requirement(name)
        req.groups = groups
        reqs.append(req)
        locked_repo.add_package(Package(Candidate(req, name=name, version="1.0"), [], ""))

    # not in the locked repository, so _make_dependency returns None and it is skipped
    unlocked = parse_requirement("nowhere")
    unlocked.groups = ["default"]
    reqs.append(unlocked)

    with uv_file_builder(project, ">=3.10", reqs, locked_repo) as builder:
        lock_path = builder.build_uv_lock()
        with lock_path.open("rb") as fp:
            lock_data = tomllib.load(fp)

    root = next(p for p in lock_data["package"] if p["name"] == PLACEHOLDER_NAME)
    assert [d["name"] for d in root["dependencies"]] == ["first"]
    assert [d["name"] for d in root["optional-dependencies"]["tui"]] == ["second"]
    # `third` belongs to no group and `nowhere` is not locked, so neither is listed
    listed = {d["name"] for d in root["dependencies"]}
    assert "third" not in listed and "nowhere" not in listed


@pytest.mark.parametrize("legacy", [False, True])
def test_uv_lock_preserves_dependency_extra_groups(project, legacy):
    from pdm.models.candidates import Candidate
    from pdm.models.markers import get_marker
    from pdm.models.repositories import Package
    from pdm.resolver.uv import UvResolver

    locked_repo = LockedRepository({}, project.sources, project.environment)
    for name in ("foo", "base", "bar-dep", "qux-dep", "shared", "conditional"):
        deps = ['base; extra != "disabled"'] if name == "foo" else []
        locked_repo.add_package(Package(Candidate(parse_requirement(name), name, "1.0"), deps))
    dependencies = [
        "foo==1.0",
        'bar-dep[inner]; extra == "bar"',
        'qux-dep; extra == "qux"',
        'shared; extra == "bar" or extra == "qux"',
        'conditional; (extra == "bar" and os_name == "nt") or (extra == "qux" and os_name == "posix")',
        'foo[bar]; extra == "all"',
    ]
    if legacy:
        dependencies = [line.split(";")[0] for line in dependencies]
    req = parse_requirement("foo[all,bar,qux]")
    locked_repo.add_package(Package(Candidate(req, "foo", "1.0"), dependencies))

    with uv_file_builder(project, ">=3.10", [req], locked_repo) as builder:
        path = builder.build_uv_lock()
        with path.open("rb") as fp:
            data = tomllib.load(fp)
        foo = next(p for p in data["package"] if p["name"] == "foo")
        assert foo["dependencies"] == [{"name": "base"}]
        for extra, platform in [("bar", "nt"), ("qux", "posix")]:
            deps = {d["name"]: d for d in foo["optional-dependencies"][extra]}
            expected_names = (
                {"bar-dep", "qux-dep", "shared", "conditional", "foo"}
                if legacy
                else {f"{extra}-dep", "shared", "conditional"}
            )
            assert set(deps) == expected_names
            if extra == "bar" or legacy:
                assert deps["bar-dep"]["extra"] == ["inner"]
            if not legacy:
                assert get_marker(deps["conditional"]["marker"]) == get_marker(f'os_name == "{platform}"')
        if not legacy:
            assert foo["optional-dependencies"]["all"] == [{"name": "foo", "extra": ["bar"]}]

        resolver = UvResolver(
            project.environment,
            requirements=[req],
            target=project.environment.spec,
            update_strategy="all",
            strategies=set(),
        )
        packages = {p.candidate.identify(): p for p in resolver._parse_uv_lock(path).packages}
        for extra in ("all", "bar", "qux"):
            deps = [parse_requirement(line) for line in packages[f"foo[{extra}]"].dependencies]
            assert deps[0].as_line() == "foo==1.0"
            assert all(
                dep.marker is not None and dep.marker.inner.only("extra") == get_marker(f'extra == "{extra}"').inner
                for dep in deps[1:]
            )


def test_build_uv_pyproject_toml_keeps_dynamic_version(project):
    project.pyproject.metadata["dynamic"] = ["version"]
    del project.pyproject.metadata["version"]
    project.pyproject.write()

    locked_repo = LockedRepository({}, project.sources, project.environment)
    with uv_file_builder(project, ">=3.10", [], locked_repo) as builder:
        path = builder.build_pyproject_toml()
        with path.open("rb") as fp:
            data = tomllib.load(fp)

    assert "version" not in data["project"]
    assert data["project"]["dynamic"] == ["version"]


def test_build_uv_lock_with_local_path_wheel(project):
    from pdm.models.candidates import Candidate
    from pdm.models.repositories import Package
    from pdm.models.requirements import FileRequirement

    wheel_name = "first-2.0.2-py2.py3-none-any.whl"
    wheel_path = FIXTURES / "artifacts" / wheel_name
    req = FileRequirement.create(path=str(wheel_path), name="first")
    req.groups = ["default"]
    candidate = Candidate(req, name="first", version="2.0.2")
    candidate.hashes.append(
        {
            "url": wheel_name,
            "file": wheel_name,
            "hash": "sha256:dummy",
        }
    )
    package = Package(candidate, [], "")

    locked_repo = LockedRepository({}, project.sources, project.environment)
    locked_repo.add_package(package)

    with uv_file_builder(project, ">=3.8", [req], locked_repo) as builder:
        path = builder.build_uv_lock()
        with path.open("rb") as fp:
            data = tomllib.load(fp)

    pkg = next(p for p in data["package"] if p["name"] == "first")
    assert "path" in pkg["source"], "local wheel source should use 'path', not 'url'"
    assert "url" not in pkg["source"]
    wheel_entry = pkg["wheels"][0]
    assert "filename" in wheel_entry, "local wheel entry should use 'filename', not 'url'"
    assert "url" not in wheel_entry
    assert wheel_entry["filename"] == wheel_name
    assert wheel_entry["hash"] == "sha256:dummy"


def test_build_uv_lock_selects_pylock_variant_by_package_marker(project):
    lockfile = {
        "lock-version": "1.0",
        "created-by": "pdm",
        "packages": [
            {
                "name": "pkg",
                "version": "1.0.0",
                "marker": "sys_platform == 'win32'",
            },
            {
                "name": "pkg",
                "version": "2.0.0",
                "marker": "sys_platform == 'linux'",
            },
        ],
    }
    locked_repo = LockedRepository(lockfile, project.sources, project.environment)
    req = parse_requirement("pkg; sys_platform == 'linux'")
    req.groups = ["default"]

    with uv_file_builder(project, ">=3.10", [req], locked_repo) as builder:
        path = builder.build_uv_lock()
        with path.open("rb") as fp:
            data = tomllib.load(fp)

    root_pkg = next(p for p in data["package"] if p["name"] != "pkg")
    assert root_pkg["dependencies"] == [
        {
            "name": "pkg",
            "version": "2.0.0",
            "source": {"registry": "https://pypi.org/simple"},
            "marker": 'sys_platform == "linux"',
        }
    ]


def test_build_uv_lock_selects_pylock_variant_per_group(project):
    project.pyproject.settings["dev-dependencies"] = {"dev": ["pkg"]}
    lockfile = {
        "lock-version": "1.0",
        "created-by": "pdm",
        "packages": [
            {
                "name": "pkg",
                "version": "2.0.0",
                "marker": "'dev' in dependency_groups",
            },
            {
                "name": "pkg",
                "version": "1.0.0",
                "marker": "'default' in dependency_groups and 'dev' not in dependency_groups",
            },
        ],
    }
    locked_repo = LockedRepository(lockfile, project.sources, project.environment)
    req = parse_requirement("pkg")
    req.groups = ["default", "dev"]

    with uv_file_builder(project, ">=3.10", [req], locked_repo) as builder:
        path = builder.build_uv_lock()
        with path.open("rb") as fp:
            data = tomllib.load(fp)

    root_pkg = next(p for p in data["package"] if p["name"] != "pkg")
    assert root_pkg["dependencies"] == [
        {
            "name": "pkg",
            "version": "1.0.0",
            "source": {"registry": "https://pypi.org/simple"},
        }
    ]
    assert root_pkg["optional-dependencies"] == {
        "dev": [
            {
                "name": "pkg",
                "version": "2.0.0",
                "source": {"registry": "https://pypi.org/simple"},
            }
        ]
    }


def test_convert_poetry(project):
    golden_file = FIXTURES / "pyproject.toml"
    assert poetry.check_fingerprint(project, golden_file)
    with cd(FIXTURES):
        result, settings = poetry.convert(project, golden_file, ns())

    assert result["authors"] == [
        {
            "name": "Sébastien Eustace",
            "email": "sebastien@eustace.io",
        },
        {
            "name": "Example, Inc.",
            "email": "inc@example.com",
        },
    ]
    assert result["name"] == "poetry"
    assert result["version"] == "1.0.0"
    assert result["license"] == {"text": "MIT"}
    assert "repository" in result["urls"]
    # `python = "~2.7 || ^3.4"`: Poetry's `~2.7` stops below 2.8, so 2.8 is excluded too.
    assert result["requires-python"] == "!=2.8.*,!=3.0.*,!=3.1.*,!=3.2.*,!=3.3.*,<4.0,>=2.7"
    assert 'cleo<0.8.0,>=0.7.6; python_version ~= "2.7"' in result["dependencies"]
    assert 'cachecontrol[filecache]<0.13.0,>=0.12.4; python_version ~= "3.4"' in result["dependencies"]
    assert "babel==2.9.0" in result["dependencies"]
    assert "mysql" in result["optional-dependencies"]
    assert "psycopg2<3.0,>=2.7" in result["optional-dependencies"]["pgsql"]
    assert len(settings["dev-dependencies"]["dev"]) == 2

    assert result["scripts"] == {"poetry": "poetry.console:run"}
    assert result["entry-points"]["blogtool.parsers"] == {".rst": "some_module:SomeClass"}
    build = settings["build"]
    assert build["includes"] == ["lib/my_package", "tests", "CHANGELOG.md"]
    assert build["excludes"] == ["my_package/excluded.py"]


@pytest.mark.parametrize(
    "constraint,expected",
    [
        ("^1.26 || ^2.0", "<3.0,>=1.26"),
        ("^1.26|^2.0", "<3.0,>=1.26"),
        ("^1.0 || ^3.0", "!=2.*,<4.0,>=1.0"),
        ("1.2.* || 1.4.*", "!=1.3.*,<1.5.0,>=1.2.0"),
        ("^1.0 || *", ""),
    ],
)
def test_convert_poetry_version_alternatives(constraint, expected):
    assert list(poetry._convert_req("foo", constraint)) == [f"foo{expected}"]
    assert list(poetry._convert_req("foo", {"version": constraint, "extras": ["bar"]})) == [f"foo[bar]{expected}"]


@pytest.mark.parametrize("constraint", ["1.0 || 1.2", "^1.0 ||", "|| ^1.0"])
def test_convert_poetry_unsupported_version_alternatives(constraint):
    with pytest.raises(ValueError, match="ersion constraint"):
        list(poetry._convert_req("foo", constraint))


@pytest.mark.parametrize("python", ["~2.7 || ^3.4", "~2.7 | ^3.4", "~2.7|^3.4"])
def test_convert_poetry_python_alternatives(python):
    assert str(poetry._convert_python(python)) == "!=2.8.*,!=3.0.*,!=3.1.*,!=3.2.*,!=3.3.*,<4.0,>=2.7"


def test_convert_poetry_sdist_only_include(project):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n'
        "include = [\n"
        '    "demo/data.json",\n'
        '    {path = "tests", format = "sdist"},\n'
        '    {path = "docs", format = ["sdist"]},\n'
        "]\n"
        "[tool.poetry.dependencies]\n",
        encoding="utf-8",
    )
    _, settings = poetry.convert(project, pyproject, ns())

    # Entries restricted to the sdist format belong to `source-includes`, not `includes`.
    assert settings["build"]["includes"] == ["demo/data.json"]
    assert settings["build"]["source-includes"] == ["tests", "docs"]


@pytest.mark.parametrize("formats", ['["sdist", "wheel"]', '["wheel", "sdist"]', '["wheel"]'])
def test_convert_poetry_include_for_wheel(project, formats):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n'
        "include = [\n"
        f'    {{path = "data/schema.json", format = {formats}}},\n'
        '    {path = "docs", format = ["sdist"]},\n'
        "]\n"
        "[tool.poetry.dependencies]\n",
        encoding="utf-8",
    )
    _, settings = poetry.convert(project, pyproject, ns())

    assert settings["build"]["includes"] == ["data/schema.json"]
    assert settings["build"]["source-includes"] == ["docs"]


def test_convert_poetry_develop_dependency(project):
    (project.root / "libs/core").mkdir(parents=True)
    (project.root / "libs/devtools").mkdir(parents=True)
    (project.root / "dist").mkdir()
    (project.root / "dist/wheeltool-1.0-py3-none-any.whl").touch()
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n'
        "[tool.poetry.dependencies]\n"
        'core = {path = "libs/core", develop = true}\n'
        "[tool.poetry.group.dev.dependencies]\n"
        'devtools = {path = "libs/devtools", develop = true}\n'
        'wheeltool = {path = "dist/wheeltool-1.0-py3-none-any.whl", develop = true}\n',
        encoding="utf-8",
    )
    result, settings = poetry.convert(project, pyproject, ns())

    # Editable requirements are only allowed in dependency groups.
    assert result["dependencies"] == ["core @ file:///${PROJECT_ROOT}/libs/core"]
    # A local archive can't be editable, Poetry ignores ``develop`` for it.
    assert settings["dev-dependencies"]["dev"] == [
        "-e file:///${PROJECT_ROOT}/libs/devtools#egg=devtools",
        "wheeltool @ file:///${PROJECT_ROOT}/dist/wheeltool-1.0-py3-none-any.whl",
    ]


def test_convert_poetry_legacy_dev_dependencies_develop(project):
    (project.root / "libs/old").mkdir(parents=True)
    (project.root / "libs/new").mkdir(parents=True)
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n'
        "[tool.poetry.dependencies]\n"
        'python = ">=3.9"\n'
        "[tool.poetry.dev-dependencies]\n"
        "devtools = [\n"
        '    {path = "libs/old", develop = true, python = "<3.11"},\n'
        '    {path = "libs/new", develop = true, python = ">=3.11"},\n'
        "]\n",
        encoding="utf-8",
    )
    _, settings = poetry.convert(project, pyproject, ns())

    assert settings["dev-dependencies"]["dev"] == [
        '-e file:///${PROJECT_ROOT}/libs/old#egg=devtools ; python_version < "3.11"',
        '-e file:///${PROJECT_ROOT}/libs/new#egg=devtools ; python_version >= "3.11"',
    ]


def test_convert_poetry_optional_dependency_in_multiple_extras(project):
    golden_file = FIXTURES / "pyproject.toml"
    with cd(FIXTURES):
        result, _ = poetry.convert(project, golden_file, ns())

    assert result["optional-dependencies"]["mysql"] == ["mysqlclient<2.0,>=1.3"]
    assert result["optional-dependencies"]["pgsql"] == ["psycopg2<3.0,>=2.7"]
    assert result["optional-dependencies"]["all"] == ["psycopg2<3.0,>=2.7", "mysqlclient<2.0,>=1.3"]


@pytest.mark.parametrize(
    "platform, matches",
    [
        ("win32", {"win32"}),
        ("=linux", {"linux"}),
        ("==linux", {"linux"}),
        ("===linux", {"linux"}),
        ("!=win32", {"linux", "darwin"}),
        ("linux || darwin", {"linux", "darwin"}),
        ("win32 || darwin,linux", {"win32"}),
        ("linux | darwin", {"linux", "darwin"}),
        ("!=linux, !=darwin", {"win32"}),
        ("'linux darwin' in", {"linux", "darwin"}),
        ("'linux darwin' not in", {"win32"}),
        ("'linux darwin'in", {"linux", "darwin"}),
        ("' linux darwin ' in", {"linux", "darwin"}),
        ("'linux2 darwin' in", {"darwin"}),
        ("'linux2 darwin' not in", {"linux", "win32"}),
        ("'darwin2 linux2' in", set()),
        ("'darwin2 linux2' not in", {"win32", "linux", "darwin"}),
        ("'linux\tdarwin' in", set()),
        ("'linux\tdarwin' not in", {"win32", "linux", "darwin"}),
        ("*", {"win32", "linux", "darwin"}),
        ("", {"win32", "linux", "darwin"}),
    ],
)
def test_convert_poetry_platform_constraint(project, platform, matches):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\n'
        f'foo = {{version = "^1.0", platform = "{platform}"}}\n',
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())
    req = parse_requirement(result["dependencies"][0])

    assert str(req.specifier) == "<2.0,>=1.0"
    for sys_platform in ("win32", "linux", "darwin"):
        assert (req.marker is None or req.marker.evaluate({"sys_platform": sys_platform})) == (sys_platform in matches)


@pytest.mark.parametrize(
    "platform",
    [
        "linux ||",
        "|| linux",
        "linux,",
        "linux,,darwin",
        "' ' in",
        "' ' not in",
        "win32,darwin",
        "linux,!=linux",
        "it's",
        "!=it's",
        "'it's' in",
    ],
)
def test_convert_poetry_platform_rejects_invalid_constraints(project, platform):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\n'
        f'foo = {{version = "^1.0", platform = "{platform}"}}\n',
        encoding="utf-8",
    )

    with pytest.raises(MetaConvertError, match="Invalid platform constraint"):
        poetry.convert(project, pyproject, ns())


def test_convert_poetry_platform_combines_with_other_markers(project):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\n'
        'foo = {version = "^1.0", platform = "win32", python = ">=3.11", '
        "markers = \"platform_machine == 'AMD64' or platform_machine == 'x86_64'\"}\n",
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())
    marker = parse_requirement(result["dependencies"][0]).marker
    assert marker is not None
    environment = {"sys_platform": "win32", "python_version": "3.11", "platform_machine": "AMD64"}
    assert marker.evaluate(environment)
    assert marker.evaluate({**environment, "platform_machine": "x86_64"})
    for key, value in (("sys_platform", "linux"), ("python_version", "3.10"), ("platform_machine", "arm64")):
        assert not marker.evaluate({**environment, key: value})


def test_convert_poetry_optional_dependency_extras_matching(project):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n'
        "[tool.poetry.dependencies]\n"
        'PyYAML = {version = "^6.0", optional = true}\n'
        "tomli = [\n"
        '    {version = "^1.0", python = "<3.8", optional = true},\n'
        '    {version = "^2.0", python = ">=3.8", optional = true},\n'
        "]\n"
        "[tool.poetry.extras]\n"
        'yaml = ["pyyaml"]\n'
        'toml = ["tomli"]\n',
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())

    assert result["dependencies"] == []
    assert result["optional-dependencies"]["yaml"] == ["PyYAML<7.0,>=6.0"]
    assert result["optional-dependencies"]["toml"] == [
        'tomli<2.0,>=1.0; python_version < "3.8"',
        'tomli<3.0,>=2.0; python_version >= "3.8"',
    ]


@pytest.mark.parametrize(
    "constraint,expected",
    [
        # Poetry's caret keeps the leftmost non-zero component unchanged.
        ("^1.2.3", "<2.0.0,>=1.2.3"),
        ("^1.2", "<2.0,>=1.2"),
        ("^1", "<2,>=1"),
        ("^0.2.3", "<0.3.0,>=0.2.3"),
        ("^0.0.3", "<0.0.4,>=0.0.3"),
        ("^0.0", "<0.1,>=0.0"),
        ("^0", "<1,>=0"),
        # PEP 440 epochs must be preserved in the upper bound and excluded from release parsing.
        ("^1!1.2.6", "<1!2.0.0,>=1!1.2.6"),
        ("^1!2.0.1", "<1!3.0.0,>=1!2.0.1"),
        ("^1!0.1.2", "<1!0.2.0,>=1!0.1.2"),
        ("^1!0.0.2", "<1!0.0.3,>=1!0.0.2"),
        ("^1!0.0", "<1!0.1,>=1!0.0"),
        ("^2!1", "<2!2,>=2!1"),
    ],
)
def test_convert_poetry_caret_constraint(project, constraint, expected):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        f'[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\nfoo = "{constraint}"\n',
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())

    assert result["dependencies"] == [f"foo{expected}"]


@pytest.mark.parametrize(
    "constraint,expected",
    [
        # Poetry's tilde allows patch-level changes when a minor is given, and
        # minor-level changes otherwise.
        ("~1.2.3", "<1.3.0,>=1.2.3"),
        ("~1.2", "<1.3,>=1.2"),
        ("~1", "<2,>=1"),
        ("~0.2.3", "<0.3.0,>=0.2.3"),
        ("~0.0", "<0.1,>=0.0"),
        ("~0", "<1,>=0"),
        ("~1!1.2.6", "<1!1.3.0,>=1!1.2.6"),
        ("~1!1.2", "<1!1.3,>=1!1.2"),
        ("~1!1", "<1!2,>=1!1"),
        ("~1!0.2.3", "<1!0.3.0,>=1!0.2.3"),
    ],
)
def test_convert_poetry_tilde_constraint(project, constraint, expected):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        f'[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\nfoo = "{constraint}"\n',
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())

    assert result["dependencies"] == [f"foo{expected}"]


def test_convert_poetry_tilde_python_constraint(project):
    """A one-component tilde on `python` used to abort the whole import.

    `~3` became `~=3`, which is not a valid PEP 440 specifier because compatible
    release requires at least two release segments.
    """
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\npython = "~3"\n',
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())

    assert result["requires-python"] == "<4,>=3"


@pytest.mark.parametrize(
    "author,expected",
    [
        ("Jane Doe <jane@example.com>", {"name": "Jane Doe", "email": "jane@example.com"}),
        ("Acme, Inc. (Support) <s@acme.io>", {"name": "Acme, Inc. (Support)", "email": "s@acme.io"}),
        ("Jane Doe", {"name": "Jane Doe"}),
        # Characters outside the strict pattern used to abort the whole import.
        ("Foo [Bar] <a@b.com>", {"name": "Foo [Bar]", "email": "a@b.com"}),
        ("Team A/B <a@b.com>", {"name": "Team A/B", "email": "a@b.com"}),
        # A bare address is an address, not a name.
        ("jane@example.com", {"email": "jane@example.com"}),
        ("<only@example.com>", {"email": "only@example.com"}),
    ],
)
def test_convert_poetry_unusual_author(project, author, expected):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        f'[tool.poetry]\nname = "demo"\nversion = "0.1.0"\nauthors = ["{author}"]\n[tool.poetry.dependencies]\n',
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())

    assert result["authors"] == [expected]


@pytest.mark.parametrize(
    "constraint,expected",
    [
        # A multi-constraint string used to keep the separating comma as part of
        # the next operator, emitting `>=1.0,,<2.0`.
        (">=1.0,<2.0", "<2.0,>=1.0"),
        (">=1.2,!=1.5,<2.0", "!=1.5,<2.0,>=1.2"),
        (">= 1.0, < 2.0", "<2.0,>=1.0"),
        # Poetry accepts a `v` prefix on the version.
        ("^v1.2.3", "<2.0.0,>=1.2.3"),
        ("~v1.2", "<1.3,>=1.2"),
        ("v1.2.3", "==1.2.3"),
    ],
)
def test_convert_poetry_multi_and_v_prefixed_constraint(project, constraint, expected):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        f'[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\nfoo = "{constraint}"\n',
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())

    assert result["dependencies"] == [f"foo{expected}"]


@pytest.mark.parametrize(
    "constraint,expected",
    [
        # Poetry writes a multi-constraint with spaces instead of a comma too;
        # only the comma form was split, so `>=2.0 <3.0` reached the requirement
        # parser as a single version and aborted the import.
        (">=2.0 <3.0", "<3.0,>=2.0"),
        (">=2.0  <3.0", "<3.0,>=2.0"),
        (">=1.0 <2.0,!=1.5", "!=1.5,<2.0,>=1.0"),
        ("^1.2.3 <2.0", "<2.0,>=1.2.3"),
    ],
)
def test_convert_poetry_space_separated_constraint(project, constraint, expected):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        f'[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\nfoo = "{constraint}"\n',
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())

    assert result["dependencies"] == [f"foo{expected}"]


def test_convert_poetry_space_separated_python_constraint(project):
    """A space-separated `python` constraint used to abort the whole import.

    `>=3.8 <4.0` was read as a single version, which is not a valid specifier.
    """
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\npython = ">=3.8 <4.0"\n',
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())

    assert result["requires-python"] == "<4.0,>=3.8"


@pytest.mark.parametrize(
    "constraint,expected",
    [
        # Poetry reads a single `=` as an exact pin, like `==`.
        ("=2.32.3", "==2.32.3"),
        ("=2.32.*", "==2.32.*"),
        ("= 2.32.3", "==2.32.3"),
        (">=1.0,=1.5", "==1.5,>=1.0"),
    ],
)
def test_convert_poetry_single_equals_constraint(project, constraint, expected):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        f'[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\nfoo = "{constraint}"\n',
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())

    assert result["dependencies"] == [f"foo{expected}"]


def test_convert_poetry_single_equals_python_constraint(project):
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\npython = "=3.11.9"\n',
        encoding="utf-8",
    )
    result, _ = poetry.convert(project, pyproject, ns())

    assert result["requires-python"] == "==3.11.9"


def test_convert_poetry_constraint_without_a_separator_is_rejected(project):
    """A constraint with no separator must not be read as a space-separated one.

    Poetry rejects ``>=1.0<2.0`` (poetry-core raises ``ParseConstraintError``), and
    the space form this converter accepts needs at least one space before the next
    operator, so the lookahead cannot be relaxed into an optional separator again.
    """
    pyproject = project.root / "pyproject.toml"
    pyproject.write_text(
        '[tool.poetry]\nname = "demo"\nversion = "0.1.0"\n[tool.poetry.dependencies]\nfoo = ">=1.0<2.0"\n',
        encoding="utf-8",
    )
    with pytest.raises(MetaConvertError, match="Invalid specifier for foo"):
        poetry.convert(project, pyproject, ns())


def test_convert_poetry_12(project):
    golden_file = FIXTURES / "poetry-new.toml"
    with cd(FIXTURES):
        result, settings = poetry.convert(project, golden_file, ns())

    assert result["dependencies"] == ["httpx", "pendulum"]
    assert settings["dev-dependencies"]["test"] == ["pytest<7.0.0,>=6.0.0", "pytest-mock"]


def test_convert_flit(project):
    golden_file = FIXTURES / "projects/flit-demo/pyproject.toml"
    assert flit.check_fingerprint(project, golden_file)
    result, settings = flit.convert(project, golden_file, None)

    assert result["name"] == "pyflit"
    assert result["version"] == "0.1.0"
    assert result["description"] == "An awesome flit demo"
    assert "classifiers" in result["dynamic"]
    assert result["authors"][0] == {
        "name": "Thomas Kluyver",
        "email": "thomas@kluyver.me.uk",
    }
    assert result["urls"]["homepage"] == "https://github.com/takluyver/flit"
    assert result["requires-python"] == ">=3.5"
    assert result["readme"] == "README.rst"
    assert result["urls"]["Documentation"] == "https://flit.readthedocs.io/en/latest/"
    assert result["dependencies"] == [
        "requests>=2.6",
        'configparser; python_version == "2.7"',
    ]

    assert result["optional-dependencies"]["test"] == [
        "pytest >=2.7.3",
        "pytest-cov",
    ]

    assert result["scripts"]["flit"] == "flit:main"
    assert result["entry-points"]["pygments.lexers"]["dogelang"] == "dogelang.lexer:DogeLexer"
    build = settings["build"]
    assert build["includes"] == ["doc/"]
    assert build["excludes"] == ["doc/*.html"]


@pytest.mark.parametrize("source_dir", ["", "src"])
@pytest.mark.parametrize("module_path", ["demo.py", "demo/__init__.py"])
@pytest.mark.parametrize("version_assignment", ['__version__ = "1.2.3"', '__version__: str = "1.2.3"'])
def test_import_flit_module_metadata(project, pdm, tmp_path, source_dir, module_path, version_assignment):
    pyproject_file = tmp_path / "legacy" / "pyproject.toml"
    pyproject_file.parent.mkdir()
    pyproject_file.write_text(
        '[tool.flit.metadata]\nmodule = "demo"\nauthor = "Example"\nauthor-email = "example@example.com"\n',
        encoding="utf-8",
    )
    source = pyproject_file.parent / source_dir / module_path
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(f'"""A demo package."""\n{version_assignment}\n', encoding="utf-8")

    pdm(["import", "-f", "flit", str(pyproject_file)], obj=project, strict=True)

    assert project.pyproject.metadata["version"] == "1.2.3"
    assert project.pyproject.metadata["description"] == "A demo package."


def test_convert_flit_author_and_maintainer_without_email(project, tmp_path):
    pyproject_file = tmp_path / "pyproject.toml"
    pyproject_file.write_text(
        '[tool.flit.metadata]\nmodule = "flit"\nauthor = "Thomas Kluyver"\nmaintainer = "Frost Ming"\n',
        encoding="utf-8",
    )
    result, _ = flit.convert(project, pyproject_file, None)

    assert result["authors"] == [{"name": "Thomas Kluyver"}]
    assert result["maintainers"] == [{"name": "Frost Ming"}]


@pytest.mark.parametrize(
    "source",
    [
        "__version__ = '1.0'\nprint 'not python 3'\n",  # invalid syntax
        "__version__ = '1.0'\x00\n",  # a null byte
    ],
)
def test_convert_flit_unparseable_module(project, tmp_path, source):
    """An unreadable module leaves version/description empty instead of aborting."""
    pyproject_file = tmp_path / "pyproject.toml"
    pyproject_file.write_text(
        '[tool.flit.metadata]\nmodule = "demo"\nauthor = "Thomas Kluyver"\n',
        encoding="utf-8",
    )
    (tmp_path / "demo.py").write_text(source, encoding="utf-8", newline="")

    result, _ = flit.convert(project, pyproject_file, None)

    assert result["name"] == "demo"
    assert result["version"] == ""
    assert result["description"] == ""


@pytest.mark.parametrize(
    "sdist_table,expected_build",
    [
        ('include = ["doc/"]', {"includes": ["doc/"]}),
        ('exclude = ["doc/*.html"]', {"excludes": ["doc/*.html"]}),
    ],
)
def test_convert_flit_sdist_with_one_of_include_and_exclude(project, tmp_path, sdist_table, expected_build):
    pyproject_file = tmp_path / "pyproject.toml"
    pyproject_file.write_text(
        '[tool.flit.metadata]\nmodule = "flit"\nauthor = "Thomas Kluyver"\n'
        'author-email = "thomas@kluyver.me.uk"\n\n'
        f"[tool.flit.sdist]\n{sdist_table}\n",
        encoding="utf-8",
    )
    _, settings = flit.convert(project, pyproject_file, None)

    assert settings["build"] == expected_build


def test_convert_flit_keywords_and_dev_requires(project, tmp_path):
    pyproject_file = tmp_path / "pyproject.toml"
    pyproject_file.write_text(
        '[tool.flit.metadata]\nmodule = "flit"\nauthor = "Thomas Kluyver"\n'
        'keywords = "packaging, flit,,wheel "\n'
        'dev-requires = ["pytest"]\n',
        encoding="utf-8",
    )
    result, _ = flit.convert(project, pyproject_file, None)

    assert result["keywords"] == ["packaging", "flit", "wheel"]
    assert result["optional-dependencies"] == {"dev": ["pytest"]}
    assert "dev-requires" not in result


def test_convert_flit_dev_requires_does_not_override_dev_extra(project, tmp_path):
    pyproject_file = tmp_path / "pyproject.toml"
    pyproject_file.write_text(
        '[tool.flit.metadata]\nmodule = "flit"\nauthor = "Thomas Kluyver"\n'
        'dev-requires = ["pytest"]\n\n'
        '[tool.flit.metadata.requires-extra]\ndev = ["tox"]\n',
        encoding="utf-8",
    )
    result, _ = flit.convert(project, pyproject_file, None)

    assert result["optional-dependencies"] == {"dev": ["tox"]}
    assert "dev-requires" not in result


def test_convert_error_preserve_metadata(project):
    pyproject_file = FIXTURES / "poetry-error.toml"
    try:
        poetry.convert(project, pyproject_file, ns())
    except MetaConvertError as e:
        assert e.data["name"] == "test-poetry"
        assert "dependencies: Version constraint" in str(e)
    else:
        pytest.fail("Should raise MetaConvertError")


def test_import_requirements_with_group(project):
    golden_file = FIXTURES / "requirements.txt"
    assert requirements.check_fingerprint(project, golden_file)
    result, settings = requirements.convert(project, golden_file, ns(group="test"))

    group = result["optional-dependencies"]["test"]
    dev_group = settings["dev-dependencies"]["dev"]
    assert "webassets==2.0" in group
    assert 'whoosh==2.7.4; sys_platform == "win32"' in group
    assert "-e git+https://github.com/pypa/pip.git@main#egg=pip" not in group
    assert "-e git+https://github.com/pypa/pip.git@main#egg=pip" in dev_group
    assert not result.get("dependencies")


def test_export_requirements_with_self(project):
    result = requirements.export(project, [], ns(self=True, hashes=False))
    assert result.strip().splitlines()[-1] == ".  # this package"


def test_export_requirements_with_editable_self(project):
    result = requirements.export(project, [], ns(editable_self=True, hashes=False))
    assert result.strip().splitlines()[-1] == "-e .  # this package"


@pytest.mark.parametrize("expandvars", [True, False])
def test_export_rejects_project_source_env_vars(project, expandvars):
    project.pyproject.settings["source"] = [{"url": "https://${USER}:${PASSWORD}@test.pypi.org/simple", "name": "pypi"}]
    with pytest.raises(PdmUsageError, match="global PDM configuration"):
        requirements.export(project, [], ns(expandvars=expandvars))


@pytest.mark.parametrize("expandvars", [True, False])
def test_export_global_source_env_vars(project, monkeypatch, expandvars):
    monkeypatch.setenv("TOKEN", "secret")
    project.global_config["pypi.private.url"] = "https://user:${TOKEN}@example.org/simple"
    project.pyproject.settings["source"] = [{"name": "private"}]
    result = requirements.export(project, [], ns(expandvars=expandvars))
    password = "secret" if expandvars else "${TOKEN}"
    assert result.strip().splitlines()[-1] == f"--extra-index-url https://user:{password}@example.org/simple"


def test_export_find_links(project, monkeypatch):
    url = "https://storage.googleapis.com/jax-releases/jax_cuda_releases.html"
    project.pyproject.settings["source"] = [{"url": url, "name": "jax", "type": "find_links"}]
    result = requirements.export(project, [], ns())
    assert result.strip().splitlines()[-1] == f"--find-links {url}"


@pytest.mark.parametrize(
    "url,trusted_host",
    [
        # A port in the trusted host must not be lost when matching.
        ("https://mirror.example.org:8443/simple", "mirror.example.org:8443"),
        # Credentials in the index URL are not part of the host.
        ("https://user:pw@mirror.example.org:8443/simple", "mirror.example.org:8443"),
        ("https://user@mirror.example.org/simple", "mirror.example.org"),
        # A trusted host without a port matches whatever port the URL uses.
        ("https://mirror.example.org:8443/simple", "mirror.example.org"),
        # Host comparison is case-insensitive.
        ("https://Mirror.Example.ORG/simple", "mirror.example.org"),
        # IPv6 literals stay bracketed.
        ("https://[::1]:8443/simple", "[::1]:8443"),
    ],
)
def test_import_requirements_trusted_host(project, tmp_path, url, trusted_host):
    req_file = tmp_path / "requirements.txt"
    req_file.write_text(f"--index-url {url}\n--trusted-host {trusted_host}\n", encoding="utf-8")
    _, settings = requirements.convert(project, req_file, ns())
    assert settings["source"] == [{"name": "pypi", "url": url, "verify_ssl": False}]


@pytest.mark.parametrize(
    "url,trusted_host",
    [
        ("https://mirror.example.org:8443/simple", "mirror.example.org:8443"),
        ("https://user:pw@mirror.example.org:8443/simple", "mirror.example.org:8443"),
        ("https://mirror.example.org/simple", "mirror.example.org"),
        ("https://[::1]:8443/simple", "[::1]:8443"),
    ],
)
def test_export_trusted_host_keeps_port(project, url, trusted_host):
    project.pyproject.settings["source"] = [{"url": url, "name": "pypi", "verify_ssl": False}]
    result = requirements.export(project, [], ns())
    assert result.strip().splitlines()[-1] == f"--trusted-host {trusted_host}"


@pytest.mark.parametrize(
    "url,trusted_host",
    [
        # A different port is not covered by the trusted host.
        ("https://mirror.example.org:8443/simple", "mirror.example.org:9999"),
        ("https://mirror.example.org/simple", "mirror.example.org:8443"),
        ("https://other.example.org:8443/simple", "mirror.example.org:8443"),
    ],
)
def test_import_requirements_untrusted_host(project, tmp_path, url, trusted_host):
    req_file = tmp_path / "requirements.txt"
    req_file.write_text(f"--index-url {url}\n--trusted-host {trusted_host}\n", encoding="utf-8")
    _, settings = requirements.convert(project, req_file, ns())
    assert settings["source"] == [{"name": "pypi", "url": url, "verify_ssl": True}]


def test_export_expands_only_project_dependency_urls(project, monkeypatch):
    monkeypatch.setenv("TEST_TOKEN", "test-value")
    line = "demo @ https://example.org/${TEST_TOKEN}/demo-1.0.tar.gz"
    req = parse_requirement(line)
    with pytest.raises(PdmUsageError, match="Environment variables"):
        requirements.export(project, [req], ns(hashes=False, expandvars=True))

    project.pyproject.metadata["dependencies"] = [line]
    result = requirements.export(project, [req], ns(hashes=False, expandvars=True))
    assert line.replace("${TEST_TOKEN}", "test-value") in result


def test_export_replace_project_root(project):
    artifact = FIXTURES / "artifacts/first-2.0.2-py2.py3-none-any.whl"
    shutil.copy2(artifact, project.root)
    with cd(project.root):
        req = parse_requirement(f"./{artifact.name}")
    result = requirements.export(project, [req], ns(hashes=False))
    assert "${PROJECT_ROOT}" not in result


@pytest.mark.usefixtures("local_finder")
def test_convert_setup_py_project(project, pdm):
    project._saved_python = None
    project.project_config["python.use_venv"] = True
    pdm(["add", "setuptools"], obj=project)
    golden_file = FIXTURES / "projects/test-setuptools/setup.py"
    assert setup_py.check_fingerprint(project, golden_file)
    result, settings = setup_py.convert(project, golden_file, ns())
    assert result == {
        "name": "mymodule",
        "version": "0.1.0",
        "description": "A test module",
        "keywords": ["one", "two"],
        "readme": "README.md",
        "authors": [{"name": "frostming"}],
        "license": {"text": "MIT"},
        "classifiers": ["Framework :: Django", "Programming Language :: Python :: 3"],
        "requires-python": ">=3.5",
        "dependencies": ['importlib-metadata; python_version<"3.10"', "requests"],
        "scripts": {"mycli": "mymodule:main"},
    }
    assert settings == {"package-dir": "src"}


def test_convert_setup_cfg_project(project, tmp_path):
    setup_cfg = tmp_path / "setup.cfg"
    setup_cfg.write_text(
        """\
[metadata]
name = demo
version = 1.2.3
description = 100% pure Python
classifiers =
    Programming Language :: Python :: 3

    Framework :: Django

[options]
install_requires =
    requests

    flask

[options.entry_points]
console_scripts =
    a = demo:a

    b = demo:b
""",
        encoding="utf-8",
    )
    result, _ = setup_py.convert(project, setup_cfg, ns())
    assert result == {
        "name": "demo",
        "version": "1.2.3",
        "description": "100% pure Python",
        "classifiers": ["Framework :: Django", "Programming Language :: Python :: 3"],
        "dependencies": ["flask", "requests"],
        "scripts": {"a": "demo:a", "b": "demo:b"},
    }


def test_convert_setup_cfg_dynamic_version(project, tmp_path):
    setup_cfg = tmp_path / "setup.cfg"
    setup_cfg.write_text("[metadata]\nname = demo\nversion = attr: demo.__version__\n", encoding="utf-8")
    result, _ = setup_py.convert(project, setup_cfg, ns())
    assert result == {"name": "demo"}


@pytest.mark.usefixtures("local_finder")
def test_convert_setup_py_value_forms(project, pdm, tmp_path):
    project._saved_python = None
    project.project_config["python.use_venv"] = True
    pdm(["add", "setuptools"], obj=project)
    setup_file = tmp_path / "demo" / "setup.py"
    setup_file.parent.mkdir()

    def convert(kwargs):
        setup_file.write_text(f"from setuptools import setup\nsetup(name='demo', {kwargs})\n", encoding="utf-8")
        result, _ = setup_py.convert(project, setup_file, ns())
        assert result.pop("name") == "demo"
        return result

    # A string has one requirement per line
    assert convert(
        "install_requires='requests\\n# comment\\nflask>=1  # comment', extras_require={'dev': 'pytest'}"
    ) == {
        "dependencies": ["flask>=1", "requests"],
        "optional-dependencies": {"dev": ["pytest"]},
    }
    # Extras with a marker
    assert convert(
        """install_requires=["requests"], extras_require={
            ":python_version<'3.8'": ["tomli", "foo; os_name=='nt'"],
            "dev:sys_platform=='win32'": ["colorama"],
            "dev": ["pytest"],
        }"""
    ) == {
        "dependencies": [
            'foo; os_name == "nt" and python_version < "3.8"',
            "requests",
            'tomli; python_version < "3.8"',
        ],
        "optional-dependencies": {"dev": ['colorama; sys_platform == "win32"', "pytest"]},
    }
    # Entry points as the text of entry_points.txt, or with several in one string
    expected = {"scripts": {"a": "demo:a", "b": "demo:b"}, "entry-points": {"my.group": {"c": "demo"}}}
    assert (
        convert("entry_points='[console_scripts]\\na = demo:a\\nb = demo:b\\n\\n[my.group]\\nc = demo\\n'") == expected
    )
    assert convert("entry_points={'console_scripts': 'a = demo:a\\nb = demo:b', 'my.group': ['c = demo']}") == expected
    # None is the same as not given
    assert convert("license=None, url=None, install_requires=None, extras_require=None, entry_points=None") == {}


def test_convert_poetry_project_with_circular_dependency(project):
    parent_file = FIXTURES / "projects/poetry-with-circular-dep/pyproject.toml"
    child_file = FIXTURES / "projects/poetry-with-circular-dep/packages/child/pyproject.toml"

    _, settings = poetry.convert(project, parent_file, ns())
    assert settings["dev-dependencies"]["dev"] == ["-e file:///${PROJECT_ROOT}/packages/child#egg=child"]

    _, settings = poetry.convert(project, child_file, ns())
    assert settings["dev-dependencies"]["dev"] == ["-e file:///${PROJECT_ROOT}/../..#egg=parent"]


def test_export_pylock_toml(core, pdm):
    project = core.create_project(FIXTURES / "projects/demo")
    golden_file = FIXTURES / "projects/demo/pylock.toml"
    result = pdm(["export", "-f", "pylock"], obj=project, strict=True)
    assert result.stdout.strip() == golden_file.read_text(encoding="utf-8").strip()
    with cd(project.root):
        result = pdm(["export", "-f", "pylock", "-L", "pdm.no_groups.lock"])
    assert result.exit_code == 1
    assert "inherit_metadata strategy is required for pylock format" in result.stderr


@pytest.mark.parametrize("source_lockfile", ["pdm.lock", "pylock.toml"])
def test_export_pylock_classifies_artifact_urls(project, pdm, source_lockfile):
    base = "https://example.invalid/packages/first-2.0.2"
    sdist = {"url": f"{base}.tar.gz?name=other.whl", "hashes": {"sha256": "1" * 64}}
    wheels = [
        {"url": f"{base}-cp311-cp311-win_amd64.whl?download=1", "hashes": {"sha256": "2" * 64}},
        {"url": f"{base}-py3-none-any.whl?download=1#fragment", "hashes": {"sha256": "3" * 64}},
    ]
    package = {"name": "first", "version": "2.0.2"}
    if source_lockfile == "pdm.lock":
        lock = {
            "metadata": {
                "groups": ["default"],
                "strategy": ["inherit_metadata", "static_urls"],
                "lock_version": "4.5.0",
            },
            "package": [
                {
                    **package,
                    "groups": ["default"],
                    "files": [
                        {"url": artifact["url"], "hash": f"sha256:{artifact['hashes']['sha256']}"}
                        for artifact in [sdist, *wheels]
                    ],
                }
            ],
        }
    else:
        lock = {
            "lock-version": "1.0",
            "created-by": "test",
            "packages": [{**package, "sdist": sdist, "wheels": wheels}],
        }
    lock_path = project.root / source_lockfile
    lock_path.write_text(tomlkit.dumps(lock), encoding="utf-8")

    result = pdm(["export", "-f", "pylock", "-L", str(lock_path)], obj=project, strict=True)
    (exported,) = tomllib.loads(result.stdout)["packages"]
    assert exported["sdist"] == sdist
    assert exported["wheels"] == wheels


@pytest.mark.parametrize(
    ("group_options", "expected_packages"),
    [
        (["--prod"], {"chardet", "idna"}),
        (["--no-default", "-G", "tests"], {"colorama", "py", "pytest", "setuptools"}),
    ],
)
@pytest.mark.parametrize("source_lockfile", ["pdm.lock", "pylock.toml"])
def test_export_pylock_toml_respects_group_selection(core, pdm, group_options, expected_packages, source_lockfile):
    project = core.create_project(FIXTURES / "projects/demo")

    result = pdm(
        ["export", "-f", "pylock", "-L", str(project.root / source_lockfile), *group_options],
        obj=project,
        strict=True,
    )
    exported = tomllib.loads(result.stdout)
    package_names = {package["name"] for package in exported["packages"]}

    assert package_names == expected_packages
    assert "extras" not in exported
    assert "dependency-groups" not in exported
    assert "default-groups" not in exported
    assert all(
        "extras" not in package.get("marker", "") and "dependency_groups" not in package.get("marker", "")
        for package in exported["packages"]
    )


def test_export_from_pylock_not_empty(core, pdm):
    """Test that exporting from pylock.toml produces non-empty output (fixes issue #3573)."""
    project = core.create_project(FIXTURES / "projects/demo")

    # Export from pylock.toml to requirements format
    with cd(project.root):
        result = pdm(["export", "-f", "requirements", "-L", "pylock.toml", "--no-hashes"], obj=project, strict=True)
        assert result.exit_code == 0

    # The output should not be empty (this was the original bug)
    output_lines = [
        line.strip() for line in result.stdout.strip().split("\n") if line.strip() and not line.strip().startswith("#")
    ]
    assert len(output_lines) > 0, "Export from pylock.toml should not be empty"

    # Should contain expected packages
    output = result.stdout
    assert any(pkg in output for pkg in ["chardet", "idna"]), "Expected at least some packages in output"


def test_export_requirements_from_pylock_compound_markers(project, pdm):
    project.pyproject.settings["dev-dependencies"] = {"dev": ["pkg-a", "pkg-b"]}
    (project.root / "pylock.toml").write_text(
        """
lock-version = "1.0"
created-by = "pdm"

[[packages]]
name = "pkg-a"
version = "1.0.0"
marker = "'dev' in dependency_groups or sys_platform == 'win32'"

[[packages]]
name = "pkg-b"
version = "1.0.0"
marker = "('dev' in dependency_groups and sys_platform == 'darwin') or ('default' in dependency_groups and sys_platform == 'linux')"
""".lstrip(),
        encoding="utf-8",
    )

    with cd(project.root):
        dev_result = pdm(
            ["export", "-f", "requirements", "-L", "pylock.toml", "-G", "dev", "--no-default", "--no-hashes"],
            obj=project,
            strict=True,
        )
        dev_lines = [
            line.strip() for line in dev_result.stdout.splitlines() if line.strip() and not line.startswith("#")
        ]
        assert dev_lines == ["pkg-a==1.0.0", 'pkg-b==1.0.0; sys_platform == "darwin"']

        prod_result = pdm(
            ["export", "-f", "requirements", "-L", "pylock.toml", "--prod", "--no-hashes"],
            obj=project,
            strict=True,
        )
        prod_lines = [
            line.strip() for line in prod_result.stdout.splitlines() if line.strip() and not line.startswith("#")
        ]
        assert prod_lines == ['pkg-a==1.0.0; sys_platform == "win32"', 'pkg-b==1.0.0; sys_platform == "linux"']


def test_parse_uv_lock_drops_the_placeholder_root(project):
    """A project with no name gets a placeholder in the generated pyproject.toml,
    so uv writes the root entry under that name. It must not become a dependency."""
    from pdm.formats.uv import PLACEHOLDER_NAME
    from pdm.resolver.uv import UvResolver

    project.pyproject._data.get("project", {}).pop("name", None)
    lock_path = project.root / "uv.lock"
    lock_path.write_text(
        dedent(
            f"""
            version = 1
            requires-python = ">=3.8"

            [[package]]
            name = "{PLACEHOLDER_NAME}"
            version = "0.0.0"
            source = {{ virtual = "." }}

            [[package]]
            name = "packaging"
            version = "24.0"
            source = {{ registry = "https://pypi.org/simple" }}
            sdist = {{ url = "https://example.invalid/packaging-24.0.tar.gz", hash = "sha256:abc" }}
            """
        ).strip(),
        encoding="utf-8",
    )

    resolver = UvResolver(
        project.environment,
        requirements=[],
        target=project.environment.spec,
        update_strategy="all",
        strategies=set(),
    )
    resolution = resolver._parse_uv_lock(lock_path)

    names = {p.candidate.name for p in resolution.packages}
    assert names == {"packaging"}, f"the placeholder root leaked into the resolution: {names}"


@pytest.mark.parametrize("version", [None, "2.0.2"])
@pytest.mark.parametrize(
    "source",
    [
        pytest.param('directory = {path = "./local", editable = false}', id="directory"),
        pytest.param('directory = {path = "./local", editable = true}', id="editable-directory"),
        pytest.param(
            'vcs = {type = "git", url = "https://example.org/first.git", '
            'commit-id = "0123456789abcdef0123456789abcdef01234567"}',
            id="vcs",
        ),
        pytest.param(
            'archive = {url = "http://fixtures.test/artifacts/first-2.0.2-py2.py3-none-any.whl", '
            'hashes = {sha256 = "HASH"}}',
            id="archive",
        ),
        pytest.param(
            'wheels = [{url = "http://fixtures.test/artifacts/first-2.0.2-py2.py3-none-any.whl", '
            'hashes = {sha256 = "HASH"}}]',
            id="wheels",
        ),
    ],
)
def test_export_pylock_optional_version(project, pdm, source, version):
    artifact = FIXTURES / "artifacts/first-2.0.2-py2.py3-none-any.whl"
    source = source.replace("HASH", hashlib.sha256(artifact.read_bytes()).hexdigest())
    local = project.root / "local"
    local.mkdir()
    local.joinpath("pyproject.toml").write_text('[project]\nname = "first"\nversion = "2.0.2"\n', encoding="utf-8")
    lock_path = project.root / "pylock.toml"
    version_line = f'version = "{version}"\n' if version is not None else ""
    lock_path.write_text(
        'lock-version = "1.0"\ncreated-by = "test"\n\n[[packages]]\nname = "first"\n' + version_line + source + "\n",
        encoding="utf-8",
    )

    result = pdm(["export", "-f", "pylock", "-L", str(lock_path)], obj=project, strict=True)

    exported = tomllib.loads(result.stdout)
    package = exported["packages"][0]
    assert package["name"] == "first"
    if version is None:
        assert "version" not in package
    else:
        assert package["version"] == version
    repository = LockedRepository(exported, [], project.environment)
    candidate = next(iter(repository.packages.values())).candidate
    assert candidate.version == version


@pytest.mark.parametrize("source", ["url", "path"])
@pytest.mark.parametrize("output_format", ["requirements", "pylock"])
def test_export_pylock_archive_hashes(project, pdm, source, output_format):
    artifact = FIXTURES / "artifacts/first-2.0.2-py2.py3-none-any.whl"
    if source == "url":
        requirement = f"http://fixtures.test/artifacts/{artifact.name}"
    else:
        shutil.copy2(artifact, project.root)
        requirement = (project.root / artifact.name).as_posix()
    project.project_config["lock.format"] = "pylock"
    pdm(["add", "--no-sync", requirement], obj=project, strict=True)
    expected = {"sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}
    saved = tomllib.loads(project.lockfile._path.read_text(encoding="utf-8"))
    assert saved["packages"][0]["archive"]["hashes"] == expected

    result = pdm(["export", "-f", output_format], obj=project, strict=True)

    if output_format == "requirements":
        assert f"--hash=sha256:{expected['sha256']}" in result.stdout
    else:
        exported = tomllib.loads(result.stdout)
        assert exported["packages"][0]["archive"]["hashes"] == expected


@pytest.mark.parametrize("lock_format", ["pdm", "pylock"])
@pytest.mark.parametrize("source", ["url", "path"])
@pytest.mark.parametrize("subdirectory", [None, "src/child", "src/a&b"])
def test_export_pylock_archive_subdirectory(project, pdm, tmp_path, pypi_indexes, lock_format, source, subdirectory):
    bundle = tmp_path / "bundle"
    child = bundle / (subdirectory or "src/child")
    for directory, name in [(bundle, "parent"), (child, "child")]:
        directory.mkdir(parents=True, exist_ok=True)
        directory.joinpath("pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "1.0"\ndependencies = []\n', encoding="utf-8"
        )
    shutil.make_archive(str(tmp_path / "bundle-1.0"), "zip", tmp_path, "bundle")
    if source == "url":
        pypi_indexes["http://archives.test/"] = {"/": tmp_path}
        url = "http://archives.test/bundle-1.0.zip"
    else:
        url = (tmp_path / "bundle-1.0.zip").as_uri()
    name = "child" if subdirectory else "parent"
    requirement = f"{name} @ {url}"
    if subdirectory:
        requirement += f"#subdirectory={quote(subdirectory)}"
    project.project_config["lock.format"] = lock_format

    pdm(["add", "--no-sync", requirement], obj=project, strict=True)
    result = pdm(["export", "-f", "pylock"], obj=project, strict=True)

    exported = tomllib.loads(result.stdout)
    package = exported["packages"][0]
    assert package["name"] == name
    assert package["archive"]["url"] == url
    assert package["archive"]["hashes"] == {
        "sha256": hashlib.sha256((tmp_path / "bundle-1.0.zip").read_bytes()).hexdigest()
    }
    if subdirectory:
        assert package["archive"]["subdirectory"] == subdirectory
    else:
        assert "subdirectory" not in package["archive"]
    repository = LockedRepository(exported, [], project.environment)
    candidate = next(iter(repository.packages.values())).candidate
    assert candidate.req.subdirectory == subdirectory


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("requests==2.31.0\t--hash=sha256:abcdef", "requests==2.31.0"),
        ('"./foo\t-bar"\t--hash=sha256:abc', '"./foo\t-bar"'),
        ("'./foo\t-bar'\t--hash=sha256:abc", "'./foo\t-bar'"),
        (
            "demo @ https://example.org/team's/demo.zip\t--hash=sha256:abc",
            "demo @ https://example.org/team's/demo.zip",
        ),
        (
            "demo @ https://example.org/team's/demo.zip --hash=sha256:abc",
            "demo @ https://example.org/team's/demo.zip",
        ),
        (
            "pkg; sys_platform=='linux -x'\t--hash=sha256:abc",
            "pkg; sys_platform=='linux -x'",
        ),
    ],
)
def test_requirement_before_options_strips_tab_separated_options(line, expected):
    assert requirements._requirement_before_options(line) == expected


def test_import_requirements_strips_tab_separated_options(project, tmp_path):
    req_file = tmp_path / "requirements.txt"
    req_file.write_text("requests==2.31.0\t--hash=sha256:abcdef\n", encoding="utf-8")
    result, _ = requirements.convert(project, str(req_file), ns())
    assert result["dependencies"] == ["requests==2.31.0"]


def test_import_requirements_strips_tab_option_after_url_with_apostrophe(project, tmp_path):
    req = "demo @ https://example.org/team's/demo.zip"
    req_file = tmp_path / "requirements.txt"
    req_file.write_text(req + "\t--hash=sha256:" + "a" * 64 + "\n", encoding="utf-8")
    result, _ = requirements.convert(project, str(req_file), ns())
    assert result["dependencies"] == [req]
