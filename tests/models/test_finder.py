import pytest
from unearth import Link, Package

from pdm.models.finder import PDMPackageFinder
from pdm.models.markers import EnvSpec


@pytest.mark.parametrize("minimal_version", [False, True])
def test_sort_wheels_by_build_number(minimal_version):
    env_spec = EnvSpec.from_spec("==3.12.1", "linux", "cpython")
    finder = PDMPackageFinder(env_spec=env_spec, minimal_version=minimal_version)
    filenames = [
        "foo-1.0-10-py3-none-any.whl",
        "foo-1.0-2a-py3-none-any.whl",
        "foo-1.0-2-py3-none-any.whl",
        "foo-1.0-py3-none-any.whl",
        "foo-1.0.tar.gz",
    ]
    packages = [Package("foo", "1.0", Link(f"https://example.org/{name}")) for name in reversed(filenames)]

    result = sorted(packages, key=finder._sort_key, reverse=True)

    assert [package.link.filename for package in result] == filenames


def test_compatible_tag_is_preferred_over_build_number():
    finder = PDMPackageFinder(env_spec=EnvSpec.from_spec("==3.12.1", "linux", "cpython"))
    specific = Package("foo", "1.0", Link("https://example.org/foo-1.0-cp312-cp312-manylinux_2_17_x86_64.whl"))
    generic = Package("foo", "1.0", Link("https://example.org/foo-1.0-3-py3-none-any.whl"))

    assert finder._sort_key(specific) > finder._sort_key(generic)
