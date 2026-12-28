from __future__ import annotations

import json
from zipfile import ZipFile

import pytest
from unearth import Link

from pdm.exceptions import PdmUsageError
from pdm.models.backends import get_backend
from pdm.models.candidates import Candidate
from pdm.models.repositories import CandidateMetadata, LockedRepository
from pdm.models.requirements import parse_requirement

URL = "https://example.org/${TEST_TOKEN}/demo-1.0.tar.gz"


@pytest.mark.parametrize(
    ("backend", "variable", "root"),
    [
        ("pdm-backend", "${TEST_TOKEN}", "file:///${PROJECT_ROOT}"),
        ("hatchling", "{env:TEST_TOKEN}", "{root:uri}"),
    ],
)
@pytest.mark.parametrize("optional", [False, True])
def test_source_metadata_only_expands_project_root(project, monkeypatch, backend, variable, root, optional):
    monkeypatch.setenv("TEST_TOKEN", "test-value")
    source = project.root / "parent"
    source.mkdir()
    build_backend = get_backend(backend).build_system()["build-backend"]
    dependency = f"demo @ https://example.org/{variable}/demo-1.0.tar.gz"
    field = "optional-dependencies.test" if optional else "dependencies"
    source.joinpath("pyproject.toml").write_text(
        f'[build-system]\nbuild-backend = "{build_backend}"\n'
        '[project]\nname = "parent"\nversion = "1.0"\n'
        f'{field} = ["{dependency}", "child @ {root}/child"]\n',
        encoding="utf-8",
    )
    name = "parent[test]" if optional else "parent"
    prepared = Candidate(parse_requirement(f"{name} @ {source.as_uri()}")).prepare(project.environment)

    deps = prepared.metadata.requires
    assert deps[0].startswith(dependency)
    assert deps[1].startswith(f"child @ {source.as_uri()}/child")
    with pytest.raises(PdmUsageError, match="Environment variables"):
        prepared.get_dependencies_from_metadata()
    if optional:
        plain = Candidate(parse_requirement(f"parent @ {source.as_uri()}"))
        assert plain.prepare(project.environment).get_dependencies_from_metadata() == []


@pytest.mark.parametrize(
    "url",
    [
        URL,
        "https://example.org/%24%7BTEST_TOKEN%7D/demo-1.0.tar.gz",
        "https://example.org/{env:TEST_TOKEN:default}/demo-1.0.tar.gz",
        "git+https://example.org/demo.git@${TEST_TOKEN}",
        "file:///${PROJECT_ROOT}/${TEST_TOKEN}/demo-1.0.tar.gz",
    ],
)
def test_wheel_dependency_url_rejected(project, url):
    wheel = project.root / "parent-1.0-py3-none-any.whl"
    with ZipFile(wheel, "w") as archive:
        archive.writestr(
            "parent-1.0.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: parent\nVersion: 1.0\nRequires-Dist: demo @ {url}\n",
        )
    prepared = Candidate(parse_requirement(wheel.as_uri())).prepare(project.environment)
    with pytest.raises(PdmUsageError, match="Environment variables"):
        prepared.get_dependencies_from_metadata()


@pytest.mark.parametrize("source", ["json", "cache", "lock"])
def test_repository_checks_metadata_without_preparing_parent(project, index, mocker, source):
    dependencies = [f"demo @ {URL}"]
    candidate = Candidate(parse_requirement("parent"), version="1.0")
    if source == "lock":
        lock = {"package": [{"name": "parent", "version": "1.0", "dependencies": dependencies}]}
        repository = LockedRepository(lock, [], project.environment)
    else:
        project.project_config["pypi.url"] = "https://my.pypi.org/simple"
        project.project_config["pypi.json_api"] = True
        repository = project.get_repository()
        if source == "cache":
            metadata = CandidateMetadata([parse_requirement(dependencies[0])], "", "")
            mocker.patch.object(repository, "_get_dependencies_from_cache", return_value=metadata)
        else:
            info = {"requires_dist": dependencies, "requires_python": "", "summary": ""}
            index["/pypi/parent/1.0/json"] = json.dumps({"info": info}).encode()
    with pytest.raises(PdmUsageError, match="Environment variables"):
        repository.get_dependencies(candidate)


@pytest.mark.parametrize("pylock", [False, True])
@pytest.mark.parametrize("direct", [False, True])
def test_locked_url_requires_exact_project_declaration(project, monkeypatch, direct, pylock):
    monkeypatch.setenv("TEST_TOKEN", "test-value")
    declared = URL if direct else URL.replace("example.org", "other.example.org")
    project.pyproject.metadata["dependencies"] = [f"demo @ {declared}"]
    if pylock:
        lock = {"lock-version": "1.0", "packages": [{"name": "demo", "version": "1.0", "archive": {"url": URL}}]}
    else:
        lock = {"package": [{"name": "demo", "version": "1.0", "url": URL, "groups": ["default"]}]}
    repository = LockedRepository(lock, [], project.environment)
    key, package = next(iter(repository.packages.items()))
    assert key[2] == URL
    if direct:
        prepared = package.candidate.prepare(project.environment)
        assert prepared.link.url == URL.replace("${TEST_TOKEN}", "test-value")
        assert package.candidate.as_lockfile_entry(project.root)["url"] == URL
    else:
        with pytest.raises(PdmUsageError, match="Environment variables"):
            package.candidate.prepare(project.environment)


def test_candidate_checks_actual_link(project):
    project.pyproject.metadata["dependencies"] = [f"demo @ {URL}"]
    req = project.get_dependencies()[0]
    candidate = Candidate(req, link=Link(URL.replace("example.org", "other.example.org")))
    with pytest.raises(PdmUsageError, match="Environment variables"):
        candidate.prepare(project.environment)


def test_direct_hatch_vcs_dependency_with_locked_revision(project, monkeypatch):
    monkeypatch.setenv("TEST_TOKEN", "test-value")
    project.pyproject.build_system.update(get_backend("hatchling").build_system())
    url = "https://user:{env:TEST_TOKEN}@example.org/demo.git"
    project.pyproject.metadata["optional-dependencies"] = {"test": [f"demo @ git+{url}@main"]}
    package = {"name": "demo", "git": url, "ref": "main", "revision": "deadc0de"}
    repository = LockedRepository({"package": [package]}, [], project.environment)
    prepared = repository.candidates["demo"].prepare(project.environment)
    assert prepared.link.url == "git+https://user:test-value@example.org/demo.git@deadc0de"


def test_direct_url_hash_retains_template(project, monkeypatch, mocker):
    monkeypatch.setenv("TEST_TOKEN", "test-value")
    project.pyproject.metadata["dependencies"] = [f"demo @ {URL}"]
    repository = project.get_repository()
    get_hash = mocker.patch.object(repository._hash_cache, "get_hash", return_value="sha256:abc")
    candidate = Candidate(project.get_dependencies()[0], version="1.0")
    assert repository.get_hashes(candidate) == [{"url": URL, "file": "demo-1.0.tar.gz", "hash": "sha256:abc"}]
    assert get_hash.call_args.args[0].url == URL.replace("${TEST_TOKEN}", "test-value")


def test_plain_metadata_url_is_usable(project, tmp_path):
    source = tmp_path / "parent"
    source.mkdir()
    url = "https://example.org/demo-1.0.tar.gz"
    source.joinpath("pyproject.toml").write_text(
        f'[project]\nname = "parent"\nversion = "1.0"\ndependencies = ["demo @ {url}"]\n',
        encoding="utf-8",
    )
    parent = Candidate(parse_requirement(source.as_uri()))
    (req,) = parent.prepare(project.environment).get_dependencies_from_metadata()
    assert Candidate(req).prepare(project.environment).link.url == url


def test_project_dependency_group_allows_url_template(project, monkeypatch):
    monkeypatch.setenv("TEST_TOKEN", "test-value")
    project.pyproject.dependency_groups["dev"] = [f"demo @ {URL}"]
    candidate = Candidate(project.get_dependencies("dev")[0])
    assert candidate.prepare(project.environment).link.url == URL.replace("${TEST_TOKEN}", "test-value")
