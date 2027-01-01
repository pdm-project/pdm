from __future__ import annotations

import os

import pytest

from pdm.models.requirements import (
    FileRequirement,
    RequirementError,
    VcsRequirement,
    filter_requirements_with_extras,
    parse_line,
    parse_requirement,
)
from tests import FIXTURES

FILE_PREFIX = "file:///" if os.name == "nt" else "file://"

REQUIREMENTS = [
    ("requests", None),
    ("requests<2.21.0,>=2.20.0", None),
    (
        'requests==2.19.0; os_name == "nt"',
        None,
    ),
    (
        'requests[security,tests]==2.8.*,>=2.8.1; python_version < "2.7"',
        None,
    ),
    (
        'pip @ https://github.com/pypa/pip/archive/1.3.1.zip ; python_version > "3.4"',
        None,
    ),
    (
        "git+http://git.example.com/MyProject.git@master#egg=MyProject",
        "MyProject @ git+http://git.example.com/MyProject.git@master",
    ),
    (
        "https://github.com/pypa/pip/archive/1.3.1.zip",
        None,
    ),
    (
        (FIXTURES / "projects/demo").as_posix(),
        "demo @ " + (FIXTURES / "projects/demo").as_uri(),
    ),
    (
        (FIXTURES / "artifacts/demo-0.0.1-py2.py3-none-any.whl").as_posix(),
        "demo @ " + (FIXTURES / "artifacts/demo-0.0.1-py2.py3-none-any.whl").as_uri(),
    ),
    (
        (FIXTURES / "projects/demo").as_posix() + "[security]",
        "demo[security] @ " + (FIXTURES / "projects/demo").as_uri(),
    ),
    (
        'requests; python_version=="3.7.*"',
        'requests; python_version == "3.7.*"',
    ),
    (
        "git+git@github.com:pypa/pip.git#egg=pip",
        "pip @ git+ssh://git@github.com/pypa/pip.git",
    ),
    pytest.param(
        "foo >=4.*, <=5.*",
        "foo<5.0,>=4.0",
    ),
    pytest.param(
        "foo (>=4.*, <=5.*)",
        "foo<5.0,>=4.0",
    ),
    pytest.param(
        "foo>=3.0+g1234; python_version>='3.6'",
        'foo>=3.0; python_version >= "3.6"',
    ),
]


def filter_requirements_to_lines(
    requirements: list[str], extras: tuple[str, ...], include_default: bool = False
) -> list[str]:
    return [
        req.as_line() for req in filter_requirements_with_extras(requirements, extras, include_default=include_default)
    ]


@pytest.mark.filterwarnings("ignore::FutureWarning")
@pytest.mark.parametrize("req, result", REQUIREMENTS)
def test_convert_req_dict_to_req_line(req, result):
    r = parse_requirement(req)
    result = result or req
    assert r.as_line() == result


def test_as_pinned_version_preserves_local_version_exclusion():
    pinned = parse_requirement("fza!=2.0+local").as_pinned_version("2.0")

    assert "2.0" in pinned.specifier
    assert "2.0+local" not in pinned.specifier
    assert str(parse_requirement("fza").as_pinned_version("2.0").specifier) == "==2.0"


@pytest.mark.parametrize("extension", ["tar.gz", "zip"])
@pytest.mark.parametrize("prefix", ["child @ ", ""])
def test_archive_requirement_subdirectory(extension, prefix):
    line = f"{prefix}https://example.org/source/archive/main.{extension}#subdirectory=src/child"
    req = parse_requirement(line)

    assert req.subdirectory == "src/child"
    assert req.as_file_link().subdirectory == "src/child"
    assert req.as_line() == line
    assert parse_requirement(req.as_line()).subdirectory == "src/child"


@pytest.mark.parametrize("url", ["https://example.org/bundle.zip", "git+https://example.org/repo.git"])
@pytest.mark.parametrize(
    "encoded, subdirectory",
    [("src/a%26b", "src/a&b"), ("src/c%2B%2B", "src/c++"), ("src/a%252Fb", "src/a%2Fb")],
)
def test_requirement_encoded_subdirectory(url, encoded, subdirectory):
    line = f"child @ {url}#subdirectory={encoded}"
    req = parse_requirement(line)

    assert req.subdirectory == subdirectory
    assert req.as_file_link().subdirectory == subdirectory
    assert req.as_line() == line
    assert parse_requirement(req.as_line()).subdirectory == subdirectory


@pytest.mark.parametrize("fragment, expected", [("", "explicit"), ("#subdirectory=src/child", "src/child")])
def test_file_requirement_explicit_subdirectory(fragment, expected):
    req = FileRequirement(
        name="child", url=f"https://example.org/source/archive/main.zip{fragment}", subdirectory="explicit"
    )

    assert req.subdirectory == expected
    assert req.as_file_link().subdirectory == expected


def test_archive_requirement_with_egg_and_subdirectory():
    req = parse_requirement("https://example.org/source/archive/main.zip#egg=child&subdirectory=src/child")

    assert req.name == "child"
    assert req.subdirectory == "src/child"
    assert req.as_line() == "child @ https://example.org/source/archive/main.zip#subdirectory=src/child"


@pytest.mark.parametrize(
    "line,expected",
    [
        ("requests; os_name=>'nt'", None),
        ("django>=2<4", None),
    ],
)
def test_illegal_requirement_line(line, expected):
    with pytest.raises(RequirementError, match=expected):
        parse_requirement(line)


@pytest.mark.parametrize("editable", [False, True])
def test_local_path_with_spaces_and_marker(editable):
    req = parse_requirement('./local pkg[test] ; python_version < "3.9"', editable)

    assert req.str_path == "./local pkg"
    assert req.extras == ("test",)
    assert str(req.marker) == 'python_version < "3.9"'
    assert req.editable is editable


def test_local_path_does_not_ignore_trailing_text():
    with pytest.raises(RequirementError):
        parse_requirement("./local[test] trailing text")


@pytest.mark.parametrize(
    "line,editable,expected_name",
    [
        (
            'git+https://github.com/org/mylib.git#egg=mylib; sys_platform == "linux"',
            False,
            "mylib",
        ),
        (
            '-e git+https://github.com/org/mylib.git#egg=mylib ; python_version >= "3.10"',
            True,
            "mylib",
        ),
        (
            'git+https://github.com/org/mylib.git#egg=mylib ; sys_platform == "linux"   ',
            False,
            "mylib",
        ),
    ],
)
def test_vcs_requirement_with_marker(line, editable, expected_name):
    req = parse_line(line)

    assert isinstance(req, VcsRequirement)
    assert req.name == expected_name
    assert req.editable is editable
    assert req.marker is not None
    roundtrip = parse_line(req.as_line())
    assert roundtrip == req
    assert str(roundtrip.marker) == str(req.marker)


def test_vcs_requirement_allows_trailing_whitespace():
    req = parse_line("git+https://github.com/org/mylib.git#egg=mylib   \t")

    assert isinstance(req, VcsRequirement)
    assert req.name == "mylib"
    assert req.marker is None


@pytest.mark.parametrize(
    "line",
    [
        "git+https://github.com/org/mylib.git trailing text",
        "git+https://github.com/org/mylib.git;",
        "git+https://github.com/org/mylib.git;   ",
    ],
)
def test_vcs_requirement_rejects_trailing_text_or_empty_marker(line):
    with pytest.raises(RequirementError):
        parse_requirement(line)


@pytest.mark.parametrize("line", ["requests >= 2.19.0", "https://github.com/pypa/pip/archive/1.3.1.zip"])
def test_not_supported_editable_requirement(line):
    with pytest.raises(RequirementError, match="Editable requirement is only supported"):
        parse_requirement(line, True)


def test_filter_requirements_with_extras():
    requirements = [
        "foo; extra == 'a'",
        "bar; extra == 'b'",
        "baz; extra == 'a' or extra == 'b'",
        "qux; extra == 'a' and extra == 'b'",
        "ping; os_name == 'nt' and extra == 'a'",
        "blah",
    ]
    assert filter_requirements_to_lines(requirements, ()) == ["blah"]
    assert filter_requirements_to_lines(requirements, ("a",)) == ["foo", "baz", 'ping; os_name == "nt"']
    assert filter_requirements_to_lines(requirements, ("b",)) == ["bar", "baz"]
    assert filter_requirements_to_lines(requirements, ("a", "b")) == [
        "foo",
        "bar",
        "baz",
        "qux",
        'ping; os_name == "nt"',
    ]
    assert filter_requirements_to_lines(requirements, ("c",)) == []
    assert filter_requirements_to_lines(requirements, ("a", "b"), include_default=True) == [
        "foo",
        "bar",
        "baz",
        "qux",
        'ping; os_name == "nt"',
        "blah",
    ]


@pytest.mark.parametrize("keep_extra_markers", [False, True])
def test_filter_requirements_preserves_extra_branches(keep_extra_markers):
    line = 'foo; (extra == "a" and python_version < "3.10") or (extra == "b" and python_version >= "3.10")'
    requirements = filter_requirements_with_extras([line], ("a",), keep_extra_markers=keep_extra_markers)
    assert len(requirements) == 1
    expected = line if keep_extra_markers else 'foo; python_version < "3.10"'
    assert requirements[0] == parse_requirement(expected)
    if not keep_extra_markers:
        assert str(requirements[0].requires_python) == "<3.10"
    assert filter_requirements_with_extras([line], ("c",), keep_extra_markers=keep_extra_markers) == []


def test_filter_requirements_retains_extra_provenance():
    lines = [
        'foo; extra == "a"',
        'bar; extra == "b"',
        'baz; extra == "a" or extra == "b"',
        'ping; os_name == "nt" and extra == "a"',
    ]
    requirements = filter_requirements_with_extras(
        [*lines, "base", 'missing; extra == "c"'], ("a", "b"), keep_extra_markers=True
    )
    assert requirements == [parse_requirement(line) for line in lines]


@pytest.mark.parametrize(
    ("first", "second", "expected_id"),
    [
        ("foo[Security_Extra]>=1.0", "foo[security-extra]>=1.0", "foo[security-extra]"),
        ("foo[security.extra]>=1.0", "foo[SECURITY_EXTRA]>=1.0", "foo[security-extra]"),
        ("foo[A_B,a.b]>=1.0", "foo[a-b]>=1.0", "foo[a-b]"),
        ("foo[My_Extra] @ https://example.org/foo.zip", "foo[my-extra] @ https://example.org/foo.zip", "foo[my-extra]"),
    ],
)
def test_requirement_normalizes_pep685_extras_in_identify_and_hash_key(first, second, expected_id):
    r1 = parse_requirement(first)
    r2 = parse_requirement(second)

    assert r1.identify() == expected_id
    assert r2.identify() == expected_id
    assert r1 == r2
    assert hash(r1) == hash(r2)
    assert r1.as_line() == first


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ("git+https://github.com/org/repo-a.git", "git+https://github.com/org/repo-b.git", False),
        ("https://example.com/a.tar.gz", "https://example.com/b.tar.gz", False),
        (
            "git+https://github.com/org/monorepo.git#subdirectory=pkg-a",
            "git+https://github.com/org/monorepo.git#subdirectory=pkg-b",
            False,
        ),
        ("git+https://github.com/org/repo.git@main", "git+https://github.com/org/repo.git@v1.0", True),
        ("git+https://github.com/org/repo.git#egg=foo", "git+https://github.com/org/repo.git", True),
        ("requests>=2.0", "requests<3.0", True),
    ],
)
def test_requirement_matches_unnamed_file_and_vcs_requirements(first, second, expected):
    assert parse_requirement(first).matches(second) is expected


def test_requirement_matches_unnamed_empty_url_returns_false():
    first = FileRequirement.create(path="./dir-a")
    assert first.key is None
    assert not first.url
    assert first.matches("https://example.com/other.tar.gz") is False


def test_add_dependencies_keeps_distinct_unnamed_url_requirements(project):
    first = "https://example.com/a.tar.gz"
    second = "https://example.com/b.tar.gz"

    project.add_dependencies([first])
    project.add_dependencies([second])

    assert project.pyproject.metadata["dependencies"] == [first, second]
