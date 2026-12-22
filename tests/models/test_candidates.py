from __future__ import annotations

import hashlib
import json
import shutil
from argparse import Namespace
from urllib.parse import quote

import pytest
from unearth import Link
from unearth.errors import HashMismatchError

from pdm.exceptions import CandidateInfoNotFound, RequirementError
from pdm.formats.requirements import convert
from pdm.models.candidates import Candidate
from pdm.models.requirements import Requirement, parse_requirement
from pdm.models.specifiers import PySpecSet
from pdm.utils import is_path_relative_to
from tests import FIXTURES


def to_lines(requirements: list[Requirement]) -> list[str]:
    return sorted([r.as_line() for r in requirements])


@pytest.mark.usefixtures("local_finder")
def test_parse_local_directory_metadata(project, is_editable):
    requirement_line = f"{(FIXTURES / 'projects/demo').as_posix()}"
    req = parse_requirement(requirement_line, is_editable)
    candidate = Candidate(req)
    assert to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata()) == [
        'chardet; os_name == "nt"',
        "idna",
    ]
    assert candidate.name == "demo"
    assert candidate.version == "0.0.1"


@pytest.mark.usefixtures("vcs", "local_finder")
def test_parse_vcs_metadata(project, is_editable):
    requirement_line = "git+https://github.com/test-root/demo.git@master#egg=demo"
    req = parse_requirement(requirement_line, is_editable)
    candidate = Candidate(req)
    assert to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata()) == [
        'chardet; os_name == "nt"',
        "idna",
    ]
    assert candidate.name == "demo"
    assert candidate.version == "0.0.1"
    lockfile = candidate.as_lockfile_entry(project.root)
    assert lockfile["ref"] == "master"
    if is_editable:
        assert "revision" not in lockfile
    else:
        assert lockfile["revision"] == "1234567890abcdef"


@pytest.mark.usefixtures("local_finder")
@pytest.mark.parametrize(
    "requirement_line",
    [
        f"{(FIXTURES / 'artifacts/demo-0.0.1.tar.gz').as_posix()}",
        f"{(FIXTURES / 'artifacts/demo-0.0.1-py2.py3-none-any.whl').as_posix()}",
    ],
)
def test_parse_artifact_metadata(requirement_line, project):
    req = parse_requirement(requirement_line)
    candidate = Candidate(req)
    assert to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata()) == [
        'chardet; os_name == "nt"',
        "idna",
    ]
    assert candidate.name == "demo"
    assert candidate.version == "0.0.1"


@pytest.mark.usefixtures("local_finder")
@pytest.mark.parametrize("archive_format", ["gztar", "zip"])
@pytest.mark.parametrize("prefix", ["child @ ", ""])
@pytest.mark.parametrize("subdirectory", ["src/child", "src/a&b"])
@pytest.mark.parametrize("via_requirements_file", [False, True])
def test_archive_candidate_in_subdirectory(
    project, tmp_path, archive_format, prefix, subdirectory, via_requirements_file
):
    source = tmp_path / "bundle"
    child = source / subdirectory
    decoy = source / "src" / "a"
    for directory, name, dependency in [
        (source, "parent", "parent-dep"),
        (child, "child", "child-dep"),
        (decoy, "decoy", "decoy-dep"),
    ]:
        directory.mkdir(parents=True, exist_ok=True)
        directory.joinpath("pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "1.0"\ndependencies = ["{dependency}"]\n',
            encoding="utf-8",
        )
    archive = shutil.make_archive(str(tmp_path / "bundle-1.0"), archive_format, tmp_path, "bundle")
    line = f"{prefix}{Link.from_path(archive).url}#subdirectory={quote(subdirectory)}"
    if via_requirements_file:
        req_file = tmp_path / "requirements.txt"
        req_file.write_text(line + "\n", encoding="utf-8")
        data, _ = convert(project, req_file, Namespace(dev=False, group=None))
        line = data["dependencies"][0]
    req = parse_requirement(line)
    candidate = Candidate(req)

    assert to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata()) == ["child-dep"]
    assert candidate.name == "child"
    assert candidate.version == "1.0"
    lockfile_entry = candidate.as_lockfile_entry(project.root)
    assert lockfile_entry["name"] == "child"
    assert lockfile_entry["subdirectory"] == subdirectory


@pytest.mark.usefixtures("local_finder")
def test_parse_metadata_with_extras(project):
    req = parse_requirement(
        f"demo[tests,security] @ {(FIXTURES / 'artifacts/demo-0.0.1-py2.py3-none-any.whl').as_uri()}"
    )
    candidate = Candidate(req)
    prepared = candidate.prepare(project.environment)
    assert prepared.link.is_wheel
    assert to_lines(prepared.get_dependencies_from_metadata()) == [
        'pytest; extra == "tests"',
        'requests; python_version >= "3.6" and extra == "security"',
    ]

    repository = project.get_repository()
    metadata = repository._get_dependencies_from_metadata(candidate)
    cached = project.get_repository()._get_dependencies_from_cache(candidate)
    assert to_lines(cached.dependencies) == to_lines(metadata.dependencies)


def test_parse_json_metadata_with_extras(project, index):
    project.project_config["pypi.url"] = "https://my.pypi.org/simple"
    dependencies = [
        'pytest; extra == "tests"',
        'requests; python_version >= "3.6" and extra == "security"',
    ]
    index["/pypi/demo/0.0.1/json"] = json.dumps(
        {
            "info": {
                "requires_dist": ["idna", *dependencies, 'sphinx; extra == "docs"'],
                "requires_python": "",
                "summary": "",
            }
        }
    ).encode()
    candidate = Candidate(parse_requirement("demo[tests,security]"), "demo", "0.0.1")
    metadata = project.get_repository()._get_dependencies_from_json(candidate)
    assert to_lines(metadata.dependencies) == dependencies


def test_json_metadata_skips_find_links_candidate(project, index):
    project.project_config["pypi.url"] = "https://my.pypi.org/simple"
    project.project_config["pypi.json_api"] = True
    project.pyproject.open_for_write()
    project.pyproject.settings["source"] = [
        {
            "name": "torch",
            "url": "http://fixtures.test/index/demo.html",
            "verify_ssl": False,
            "type": "find_links",
        }
    ]
    project.pyproject.write(False)
    index["/pypi/demo/0.0.1/json"] = json.dumps(
        {
            "info": {
                "requires_dist": ["nvidia-cuda"],
                "requires_python": "",
                "summary": "",
            }
        }
    ).encode()
    candidate = Candidate(
        parse_requirement("demo"),
        "demo",
        "0.0.1",
        link=Link(
            "http://fixtures.test/artifacts/demo-0.0.1-py2.py3-none-any.whl",
            comes_from="http://fixtures.test/index/demo.html",
        ),
    )
    repo = project.get_repository()
    with pytest.raises(CandidateInfoNotFound):
        repo._get_dependencies_from_json(candidate)
    deps, _, _ = repo.get_dependencies(candidate)
    assert to_lines(deps) == ['chardet; os_name == "nt"', "idna"]


def test_json_metadata_matches_candidate_index_source(project, index, pypi_indexes):
    alt_index: dict[str, bytes] = {}
    pypi_indexes["https://alt.pypi.org/"] = ({"/": FIXTURES}, alt_index, False)
    index["/pypi/demo/0.0.1/json"] = json.dumps(
        {"info": {"requires_dist": ["wrong-dep"], "requires_python": "", "summary": ""}}
    ).encode()
    alt_index["/pypi/demo/0.0.1/json"] = json.dumps(
        {"info": {"requires_dist": ["alt-dep"], "requires_python": "", "summary": ""}}
    ).encode()
    project.pyproject.open_for_write()
    project.pyproject.settings["source"] = [
        {"name": "pypi", "url": "https://my.pypi.org/simple"},
        {"name": "alt", "url": "https://alt.pypi.org/simple"},
    ]
    project.pyproject.write(False)
    repo = project.get_repository()

    alt_candidate = Candidate(
        parse_requirement("demo"),
        "demo",
        "0.0.1",
        link=Link("https://alt.pypi.org/files/demo-0.0.1.whl", comes_from="https://alt.pypi.org/simple/demo/"),
    )
    assert to_lines(repo._get_dependencies_from_json(alt_candidate).dependencies) == ["alt-dep"]

    # When the matching source returns 404, do not fall back to another index.
    del alt_index["/pypi/demo/0.0.1/json"]
    with pytest.raises(CandidateInfoNotFound):
        repo._get_dependencies_from_json(alt_candidate)

    # Do not match URL prefixes across path segment boundaries.
    boundary_candidate = Candidate(
        parse_requirement("demo"),
        "demo",
        "0.0.1",
        link=Link("https://my.pypi.org/files/demo-0.0.1.whl", comes_from="https://my.pypi.org/simple2/demo/"),
    )
    with pytest.raises(CandidateInfoNotFound):
        repo._get_dependencies_from_json(boundary_candidate)

    # Match even when the configured source URL carries credentials.
    project.pyproject.open_for_write()
    project.pyproject.settings["source"] = [
        {"name": "pypi", "url": "https://user:pass@my.pypi.org/simple"},
    ]
    project.pyproject.write(False)
    repo = project.get_repository()
    auth_candidate = Candidate(
        parse_requirement("demo"),
        "demo",
        "0.0.1",
        link=Link("https://my.pypi.org/files/demo-0.0.1.whl", comes_from="https://my.pypi.org/simple/demo/"),
    )
    assert to_lines(repo._get_dependencies_from_json(auth_candidate).dependencies) == ["wrong-dep"]


def test_json_metadata_skips_non_named_local_and_find_links_sources(project, index):
    project.project_config["pypi.url"] = "https://my.pypi.org/simple"
    index["/pypi/demo/0.0.1/json"] = json.dumps(
        {"info": {"requires_dist": ["wrong-dep"], "requires_python": "", "summary": ""}}
    ).encode()
    repo = project.get_repository()

    non_named = Candidate(
        parse_requirement("demo @ http://fixtures.test/artifacts/demo-0.0.1-py2.py3-none-any.whl"),
        "demo",
        "0.0.1",
    )
    with pytest.raises(CandidateInfoNotFound):
        repo._get_dependencies_from_json(non_named)

    local_candidate = Candidate(
        parse_requirement("demo"),
        "demo",
        "0.0.1",
        link=Link((FIXTURES / "artifacts/demo-0.0.1-py2.py3-none-any.whl").as_uri()),
    )
    with pytest.raises(CandidateInfoNotFound):
        repo._get_dependencies_from_json(local_candidate)

    project.pyproject.open_for_write()
    project.pyproject.settings["source"] = [
        {
            "name": "direct",
            "url": "http://fixtures.test/artifacts/demo-0.0.1-py2.py3-none-any.whl",
            "verify_ssl": False,
            "type": "find_links",
        },
        {"name": "pypi", "url": "https://my.pypi.org/simple", "type": "find_links"},
    ]
    project.pyproject.write(False)
    repo = project.get_repository()

    direct_candidate = Candidate(
        parse_requirement("demo"),
        "demo",
        "0.0.1",
        link=Link("http://fixtures.test/artifacts/demo-0.0.1-py2.py3-none-any.whl"),
    )
    with pytest.raises(CandidateInfoNotFound):
        repo._get_dependencies_from_json(direct_candidate)

    no_link_candidate = Candidate(parse_requirement("demo"), "demo", "0.0.1")
    with pytest.raises(CandidateInfoNotFound):
        repo._get_dependencies_from_json(no_link_candidate)


@pytest.mark.usefixtures("local_finder")
def test_parse_remote_link_metadata(project):
    req = parse_requirement("http://fixtures.test/artifacts/demo-0.0.1-py2.py3-none-any.whl")
    candidate = Candidate(req)
    prepared = candidate.prepare(project.environment)
    assert prepared.link.is_wheel
    assert to_lines(prepared.get_dependencies_from_metadata()) == [
        'chardet; os_name == "nt"',
        "idna",
    ]
    assert candidate.name == "demo"
    assert candidate.version == "0.0.1"


@pytest.mark.usefixtures("local_finder")
@pytest.mark.parametrize(
    "req_str",
    [
        "demo @ file:///${PROJECT_ROOT}/tests/fixtures/artifacts/demo-0.0.1-py2.py3-none-any.whl",
        "demo @ file:///${PROJECT_ROOT}/tests/fixtures/artifacts/demo-0.0.1.tar.gz",
        "demo @ file:///${PROJECT_ROOT}/tests/fixtures/projects/demo",
        "-e ./tests/fixtures/projects/demo",
        "-e file:///${PROJECT_ROOT}/tests/fixtures/projects/demo#egg=demo",
        "-e file:///${PROJECT_ROOT}/tests/fixtures/projects/demo#-with-hash#egg=demo",
    ],
)
def test_expand_project_root_in_url(req_str, core):
    project = core.create_project(FIXTURES.parent.parent)
    if req_str.startswith("-e "):
        req = parse_requirement(req_str[3:], True)
    else:
        req = parse_requirement(req_str)
    req.relocate(project.backend)
    candidate = Candidate(req)
    assert to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata()) == [
        'chardet; os_name == "nt"',
        "idna",
    ]
    lockfile_entry = candidate.as_lockfile_entry(project.root)
    if "path" in lockfile_entry:
        assert lockfile_entry["path"].startswith("./")
    else:
        assert "${PROJECT_ROOT}" in lockfile_entry["url"]


@pytest.mark.usefixtures("local_finder")
def test_parse_project_file_on_build_error(project):
    req = parse_requirement(f"{(FIXTURES / 'projects/demo-failure').as_posix()}")
    candidate = Candidate(req)
    assert to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata()) == [
        'chardet; os_name == "nt"',
        "idna",
    ]
    assert candidate.name == "demo"
    assert candidate.version == "0.0.1"


@pytest.mark.usefixtures("local_finder")
def test_parse_project_file_on_build_error_with_extras(project):
    req = parse_requirement(f"{(FIXTURES / 'projects/demo-failure').as_posix()}")
    req.extras = ("security", "tests")
    candidate = Candidate(req)
    deps = to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata())
    assert 'requests; python_version >= "3.6" and extra == "security"' in deps
    assert 'pytest; extra == "tests"' in deps
    assert candidate.name == "demo"
    assert candidate.version == "0.0.1"


@pytest.mark.usefixtures("local_finder")
def test_parse_project_file_on_build_error_no_dep(project):
    req = parse_requirement(f"{(FIXTURES / 'projects/demo-failure-no-dep').as_posix()}")
    candidate = Candidate(req)
    assert to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata()) == []
    assert candidate.name == "demo"
    assert candidate.version == "0.0.1"


@pytest.mark.usefixtures("local_finder")
def test_parse_poetry_project_metadata(project, is_editable):
    req = parse_requirement(f"{(FIXTURES / 'projects/poetry-demo').as_posix()}", is_editable)
    candidate = Candidate(req)
    requests_dep = "requests<3.0,>=2.6"
    assert to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata()) == [requests_dep]
    assert candidate.name == "poetry-demo"
    assert candidate.version == "0.1.0"


@pytest.mark.usefixtures("local_finder")
def test_parse_flit_project_metadata(project, is_editable):
    req = parse_requirement(f"{(FIXTURES / 'projects/flit-demo').as_posix()}", is_editable)
    candidate = Candidate(req)
    deps = to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata())
    requests_dep = "requests>=2.6"
    assert requests_dep in deps
    assert 'configparser; python_version == "2.7"' in deps
    assert candidate.name == "pyflit"
    assert candidate.version == "0.1.0"


@pytest.mark.usefixtures("vcs", "local_finder")
def test_vcs_candidate_in_subdirectory(project, is_editable):
    line = "git+https://github.com/test-root/demo-parent-package.git@master#egg=package-a&subdirectory=package-a"
    req = parse_requirement(line, is_editable)
    candidate = Candidate(req)
    assert to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata()) == ["flask"]
    assert candidate.version == "0.1.0"

    line = "git+https://github.com/test-root/demo-parent-package.git@master#egg=package-b&subdirectory=package-b"
    req = parse_requirement(line, is_editable)
    candidate = Candidate(req)
    expected_deps = ["django"]
    assert to_lines(candidate.prepare(project.environment).get_dependencies_from_metadata()) == expected_deps
    tail = "+editable" if is_editable else ""
    assert candidate.version == f"0.1.0{tail}"


@pytest.mark.usefixtures("local_finder")
def test_sdist_candidate_with_wheel_cache(project, mocker):
    file_link = Link((FIXTURES / "artifacts/demo-0.0.1.tar.gz").as_uri())
    built_path = FIXTURES / "artifacts/demo-0.0.1-py2.py3-none-any.whl"
    wheel_cache = project.make_wheel_cache()
    cache_path = wheel_cache.get_path_for_link(file_link, project.environment.spec)
    if not cache_path.exists():
        cache_path.mkdir(parents=True)
    shutil.copy2(built_path, cache_path)
    req = parse_requirement(file_link.url)
    downloader = mocker.patch("unearth.finder.unpack_link")
    prepared = Candidate(req).prepare(project.environment)
    prepared.metadata
    downloader.assert_not_called()
    assert prepared._cached.name == built_path.name

    prepared._cached = None
    builder = mocker.patch("pdm.builders.WheelBuilder.build")
    wheel = prepared.build()
    builder.assert_not_called()
    assert wheel.name == built_path.name


@pytest.mark.usefixtures("vcs", "local_finder")
def test_cache_vcs_immutable_revision(project):
    req = parse_requirement("git+https://github.com/test-root/demo.git@master#egg=demo")
    candidate = Candidate(req)
    candidate.prepare(project.environment).build()
    assert not is_path_relative_to(candidate.prepared._get_build_cache(), project.cache_dir)
    assert candidate.get_revision() == "1234567890abcdef"

    req = parse_requirement("git+https://github.com/test-root/demo.git@1234567890abcdef#egg=demo")
    candidate = Candidate(req)
    candidate.prepare(project.environment).build()
    assert is_path_relative_to(candidate.prepared._get_build_cache(), project.cache_dir)
    assert candidate.get_revision() == "1234567890abcdef"

    # test the revision can be got correctly after cached
    prepared = Candidate(req).prepare(project.environment)
    assert not prepared._source_dir
    assert prepared.revision == "1234567890abcdef"


@pytest.mark.usefixtures("local_finder")
def test_cache_egg_info_sdist(project):
    req = parse_requirement("demo @ http://fixtures.test/artifacts/demo-0.0.1.tar.gz")
    candidate = Candidate(req)
    candidate.prepare(project.environment).build()
    assert is_path_relative_to(candidate.prepared._get_build_cache(), project.cache_dir)


def test_invalidate_incompatible_wheel_link(project):
    project.project_config["pypi.url"] = "https://my.pypi.org/simple"
    project.environment.python_requires = PySpecSet(">=3.6")
    project.environment.__dict__["spec"] = project.environment.spec.replace(platform="linux")
    req = parse_requirement("demo")
    prepared = Candidate(
        req,
        name="demo",
        version="0.0.1",
        link=Link("http://fixtures.test/artifacts/demo-0.0.1-cp36-cp36m-win_amd64.whl"),
    ).prepare(project.environment)
    prepared._obtain(True)
    assert prepared._cached.name == prepared.link.filename == "demo-0.0.1-cp36-cp36m-win_amd64.whl"

    prepared._obtain(False)
    assert prepared._cached.name == prepared.link.filename == "demo-0.0.1-py2.py3-none-any.whl"


def test_legacy_pep345_tag_link(project):
    project.project_config["pypi.url"] = "https://my.pypi.org/simple"
    req = parse_requirement("pep345-legacy")
    repo = project.get_repository()
    _ = next(iter(repo.find_candidates(req)))


@pytest.mark.filterwarnings("ignore::FutureWarning")
def test_ignore_invalid_py_version(project):
    project.project_config["pypi.url"] = "https://my.pypi.org/simple"
    req = parse_requirement("wheel")
    repo = project.get_repository()
    _ = next(iter(repo.find_candidates(req)))


def test_fetch_hashes_raises_worker_errors(project, mocker):
    repo = project.get_repository()
    candidates = [Candidate(parse_requirement("demo")), Candidate(parse_requirement("foo"))]

    def get_hashes(candidate):
        if candidate.name == "foo":
            raise OSError("cache went away")
        return [{"url": "https://example.org/demo-0.0.1.tar.gz", "hash": "sha256:abc"}]

    mocker.patch.object(repo, "get_hashes", side_effect=get_hashes)
    with pytest.raises(OSError, match="cache went away"):
        repo.fetch_hashes(candidates)


def test_find_candidates_from_find_links(project):
    project.pyproject.settings["source"] = [
        {"name": "pypi", "url": "http://fixtures.test/index/demo.html", "verify_ssl": False, "type": "find_links"}
    ]
    project.pyproject.write(False)
    repo = project.get_repository()
    candidates = list(repo.find_candidates(parse_requirement("demo")))
    assert len(candidates) == 1
    assert candidates[0].link.filename == "demo-0.0.1-py2.py3-none-any.whl"


def test_parse_metadata_from_pep621(project, mocker):
    builder = mocker.patch("pdm.builders.wheel.WheelBuilder.build")
    req = parse_requirement(f"test-hatch @ {(FIXTURES / 'projects/test-hatch-static').as_uri()}")
    candidate = Candidate(req)
    distribution = candidate.prepare(project.environment).metadata
    assert sorted(distribution.requires) == ["click", "requests"]
    assert distribution.metadata["Summary"] == "Test hatch project"
    builder.assert_not_called()


def test_parse_metadata_with_dynamic_fields(project, local_finder):
    req = parse_requirement(f"demo-package @ {(FIXTURES / 'projects/demo-src-package').as_uri()}")
    candidate = Candidate(req)
    metadata = candidate.prepare(project.environment).metadata
    assert not metadata.requires
    assert metadata.version == "0.1.0"


def test_get_metadata_for_non_existing_path(project):
    req = parse_requirement("file:///${PROJECT_ROOT}/non-existing-path")
    candidate = Candidate(req)
    with pytest.raises(RequirementError, match=r"The local path '.+' does not exist"):
        candidate.prepare(project.environment).metadata


@pytest.mark.usefixtures("local_finder")
def test_build_recovers_from_missing_cached_wheel(project, tmp_path, mocker):
    req = parse_requirement(f"demo @ {(FIXTURES / 'artifacts/demo-0.0.1.tar.gz').as_uri()}")
    candidate = Candidate(req)
    prepared = candidate.prepare(project.environment)
    prepared._obtain(allow_all=False)
    built_wheel = FIXTURES / "artifacts/demo-0.0.1-py2.py3-none-any.whl"
    prepared._cached = tmp_path / "missing-0.0.1-py2.py3-none-any.whl"

    builder = mocker.patch("pdm.builders.WheelBuilder.build", return_value=str(built_wheel))
    wheel = prepared.build()

    builder.assert_called_once()
    assert wheel == built_wheel
    assert prepared._cached == built_wheel


@pytest.mark.usefixtures("local_finder")
@pytest.mark.parametrize("persistent", [True, False])
def test_locked_sdist_cache_tracks_verified_archive(project, mocker, persistent):
    archive = FIXTURES / "artifacts/demo-0.0.1.tar.gz"
    wheel = FIXTURES / "artifacts/demo-0.0.1-py2.py3-none-any.whl"
    req = parse_requirement(f"demo @ {archive.as_uri()}")
    good = {"hash": "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()}
    bad = {"hash": "sha256:" + "0" * 64}

    def prepare(*hashes):
        candidate = Candidate(req)
        candidate.hashes = list(hashes)
        return candidate.prepare(project.environment)

    prepared = prepare(bad, good)
    mocker.patch.object(prepared, "should_cache", return_value=persistent)
    builder = mocker.patch("pdm.builders.WheelBuilder.build", side_effect=lambda dest, **kw: shutil.copy2(wheel, dest))
    built = prepared.build()
    assert is_path_relative_to(built, project.cache_dir) == persistent
    with pytest.raises(HashMismatchError):
        prepare(bad).build()
    downloader = mocker.patch("unearth.finder.unpack_link")
    assert prepare(good).build() == built
    downloader.assert_not_called()
    builder.assert_called_once()


@pytest.mark.usefixtures("local_finder")
@pytest.mark.parametrize("legacy_cache", [True, False])
def test_locked_sdist_revalidates_after_metadata(project, legacy_cache):
    archive = FIXTURES / "artifacts/demo-0.0.1.tar.gz"
    link = Link(f"{archive.as_uri()}#sha256={'0' * 64}" if legacy_cache else archive.as_uri())
    candidate = Candidate(parse_requirement("demo"), link=link)
    if legacy_cache:
        path = project.make_wheel_cache().get_path_for_link(link, project.environment.spec)
        path.mkdir(parents=True)
        shutil.copy2(FIXTURES / "artifacts/demo-0.0.1-py2.py3-none-any.whl", path)
    prepared = candidate.prepare(project.environment)
    assert prepared.metadata.version == "0.0.1"
    assert (prepared._cached is not None) == legacy_cache
    candidate.hashes = [{"hash": "sha256:" + "0" * 64}]
    with pytest.raises(HashMismatchError):
        prepared.build()
