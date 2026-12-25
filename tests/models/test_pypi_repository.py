from __future__ import annotations

import pytest
from unearth import PackageFinder

from pdm._types import RepositoryConfig
from pdm.exceptions import CandidateNotFound
from pdm.models.repositories import PyPIRepository
from pdm.models.requirements import parse_requirement
from tests import FIXTURES


@pytest.fixture
def pypi_repository(project) -> PyPIRepository:
    source = RepositoryConfig(
        config_prefix="pypi", name="local", url=(FIXTURES / "artifacts").as_uri(), type="find_links"
    )
    return PyPIRepository([source], project.environment)


def test_find_candidates_looks_up_each_package_once(pypi_repository, mocker):
    find_all_packages = mocker.spy(PackageFinder, "find_all_packages")
    first_req = parse_requirement("demo>=0.0.1")
    second_req = parse_requirement("demo<1")

    first = list(pypi_repository.find_candidates(first_req))
    second = list(pypi_repository.find_candidates(second_req))

    assert find_all_packages.call_count == 1
    assert [c.link for c in first] == [c.link for c in second] != []
    assert all(c.req is first_req for c in first)
    assert all(c.req is second_req for c in second)

    # Pinned requirements may select yanked versions, so the packages can be different
    list(pypi_repository.find_candidates(parse_requirement("demo==0.0.1")))
    assert find_all_packages.call_count == 2


def test_find_candidates_retries_after_not_found(pypi_repository, mocker):
    find_all_packages = mocker.spy(PackageFinder, "find_all_packages")

    for _ in range(2):
        with pytest.raises(CandidateNotFound):
            list(pypi_repository.find_candidates(parse_requirement("not-there")))
    assert find_all_packages.call_count == 2
